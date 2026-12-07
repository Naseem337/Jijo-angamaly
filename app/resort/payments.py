"""Cashfree payment links over plain httpx (no SDK), a signed-webhook check, and a mock for local tests.

Env: PAYMENT_PROVIDER=cashfree (selects this client), CASHFREE_APP_ID and CASHFREE_SECRET_KEY (API; the secret key also
signs the webhook), CASHFREE_ENV=sandbox | production, RESORT_WHATSAPP_NUMBER (optional, the business number: after paying,
the guest is sent back to the chat).
Without these `build_payments()` returns MockPayments, which hands out a fake link so the whole flow can be tried
locally; staff can then mark the booking paid from the dashboard.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import parse_qsl

import httpx

log = logging.getLogger(__name__)

API_BASE = {"sandbox": "https://sandbox.cashfree.com/pg", "production": "https://api.cashfree.com/pg"}
API_VERSION = "2026-01-01"  # x-api-version: the current version in the Cashfree API reference (checked 2026-12)
# Cashfree: link_id is at most 50 characters, letters, digits, '-' and '_' only
LINK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,50}$")
HOLD_MINUTES = 9  # a payment link is open for the 9-minute hold (owner: RESORT_HOLD_MINUTES default)
IST = timezone(timedelta(hours=5, minutes=30))


class PaymentError(RuntimeError):
    pass


@dataclass(frozen=True)
class PaymentLink:
    id: str
    url: str


class Payments(Protocol):
    def create_payment_link(self, amount_rupees: int, booking_id: str, name: str, phone: str,
                            description: str, expire_by: int) -> PaymentLink: ...

    def cancel_link(self, link_id: str) -> None: ...


class CashfreePayments:
    def __init__(self, app_id: str, secret_key: str, env: str, *, http: httpx.Client | None = None,
                 return_url: str = "", notify_url: str = "") -> None:
        self._base = API_BASE[env]
        self._headers = {"x-client-id": app_id, "x-client-secret": secret_key, "x-api-version": API_VERSION,
                         "Content-Type": "application/json", "Accept": "application/json"}
        self._return_url = return_url  # where the payment page sends the guest after paying (a wa.me link)
        self._notify_url = notify_url  # link_meta.notify_url: Cashfree posts this link's webhooks here (https only)
        self._http = http or httpx.Client(timeout=20)

    def create_payment_link(self, amount_rupees: int, booking_id: str, name: str, phone: str,
                            description: str, expire_by: int) -> PaymentLink:
        """A link for the advance, open for HOLD_MINUTES from now. `expire_by` (unix time) is not used: the hold is
        always the same length. The link id is the hold id plus a random suffix, so a new link for the same booking
        never clashes with an old one (the webhook takes the booking id back off the front)."""
        now = datetime.now(IST)
        link_id = f"{booking_id}-{secrets.token_hex(3)}"
        if not LINK_ID_RE.match(link_id):  # refused here: Cashfree would reject it, and the webhook could not map it back
            raise PaymentError(f"link id not allowed by Cashfree (50 characters, letters, digits, - and _): {link_id[:60]}")
        digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
        body: dict[str, Any] = {
            "link_id": link_id,
            "link_amount": float(f"{float(amount_rupees):.2f}"),  # rupees, two decimals
            "link_currency": "INR",
            "link_purpose": (description or "Booking advance")[:200],
            "customer_details": {"customer_name": name or "Guest", "customer_phone": digits},
            "link_expiry_time": (now + timedelta(minutes=HOLD_MINUTES)).isoformat(timespec="seconds"),
            "link_notify": {"send_sms": False, "send_email": False},
            "link_partial_payments": False,
        }
        meta: dict[str, str] = {}
        if self._return_url:
            meta["return_url"] = self._return_url
        if self._notify_url:
            meta["notify_url"] = self._notify_url
        if meta:
            body["link_meta"] = meta
        try:
            resp = self._http.post(f"{self._base}/links", json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise PaymentError(f"Cashfree request failed: {type(exc).__name__}") from exc
        if resp.status_code not in (200, 201):
            raise PaymentError(f"Cashfree HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if not data.get("link_url"):
            raise PaymentError("Cashfree returned no link_url")
        return PaymentLink(data.get("link_id") or link_id, data["link_url"])

    def cancel_link(self, link_id: str) -> None:
        """Close a link so it can no longer be paid. Already closed or paid is fine."""
        try:
            self._http.post(f"{self._base}/links/{link_id}/cancel", headers=self._headers)
        except httpx.HTTPError as exc:
            raise PaymentError(f"Cashfree request failed: {type(exc).__name__}") from exc

    def close_link(self, link_id: str) -> None:
        """Close a link and CONFIRM Cashfree closed it (package renewal only). Anything but a 200 raises, so the caller
        can stop before it makes a replacement link."""
        try:
            resp = self._http.post(f"{self._base}/links/{link_id}/cancel", headers=self._headers)
        except httpx.HTTPError as exc:
            raise PaymentError(f"Cashfree request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise PaymentError(f"Cashfree did not confirm the cancel of {link_id}: HTTP {resp.status_code}")

    def link_status(self, link_id: str) -> dict[str, Any]:
        """Ask Cashfree whether this link has been paid, so a missed webhook never leaves a guest unconfirmed."""
        try:
            resp = self._http.get(f"{self._base}/links/{link_id}", headers=self._headers)
        except httpx.HTTPError as exc:
            raise PaymentError(f"Cashfree request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise PaymentError(f"Cashfree HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        status = str(data.get("link_status") or "").upper()  # ACTIVE | PAID | EXPIRED | CANCELLED | PARTIALLY_PAID
        return {"paid": status == "PAID", "payment_id": "",  # the payment id is not read here (the webhook has it)
                "status": "created" if status == "ACTIVE" else status.lower(),  # created = open, as the callers expect
                "amount_paid": int(float(data.get("link_amount_paid") or 0)),
                "failed_payment_id": ""}


class MockPayments:
    """Local testing: a fake link, no money."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.paid_links: dict[str, str] = {}  # link id -> payment id, for tests
        self.failed_links: dict[str, str] = {}  # link id -> failed payment id, for tests

    def cancel_link(self, link_id: str) -> None:
        self.cancelled = [*getattr(self, "cancelled", []), link_id]

    def close_link(self, link_id: str) -> None:
        self.cancel_link(link_id)

    def link_status(self, link_id: str) -> dict[str, Any]:
        paid = link_id in self.paid_links
        amount = next((c["amount"] for c in self.created if c["id"] == link_id), 0) if paid else 0
        return {"paid": paid, "payment_id": self.paid_links.get(link_id, ""), "amount_paid": amount,
                "status": "paid" if paid else "created",
                "failed_payment_id": self.failed_links.get(link_id, "")}

    def create_payment_link(self, amount_rupees: int, booking_id: str, name: str, phone: str,
                            description: str, expire_by: int) -> PaymentLink:
        link_id = "plink_mock_" + secrets.token_hex(4)
        self.created.append({"id": link_id, "amount": amount_rupees, "booking_id": booking_id,
                             "name": name, "phone": phone})
        return PaymentLink(link_id, f"https://payments.example/mock/{link_id}")


def build_payments(http: httpx.Client | None = None) -> Payments:
    """Cashfree when PAYMENT_PROVIDER=cashfree and its keys are set; the mock otherwise. A bad CASHFREE_ENV stops the
    start-up: a wrong environment must never send real links silently. Secrets are never logged."""
    provider = os.environ.get("PAYMENT_PROVIDER", "").strip().lower()
    app_id, secret = os.environ.get("CASHFREE_APP_ID", ""), os.environ.get("CASHFREE_SECRET_KEY", "")
    if provider == "cashfree" and app_id and secret:
        env = os.environ.get("CASHFREE_ENV", "").strip().lower()
        if env not in API_BASE:
            raise ValueError("CASHFREE_ENV must be 'sandbox' or 'production'")
        number = "".join(ch for ch in os.environ.get("RESORT_WHATSAPP_NUMBER", "") if ch.isdigit())
        base = os.environ.get("RESORT_PUBLIC_URL", "").strip().rstrip("/")  # the app's public https address
        notify = f"{base}/resort/cashfree/webhook" if base.startswith("https://") else ""
        if not notify:
            log.warning("RESORT_PUBLIC_URL is not an https address: payment links carry no notify_url")
        return CashfreePayments(app_id, secret, env, http=http,
                                return_url=f"https://wa.me/{number}" if number else "", notify_url=notify)
    log.warning("PAYMENT_PROVIDER=cashfree with CASHFREE_APP_ID and CASHFREE_SECRET_KEY not set: using mock payment links")
    return MockPayments()


def verify_webhook_signature(body: bytes, timestamp: str | None, signature: str | None, secret: str) -> bool:
    """Cashfree signs timestamp + raw body: x-webhook-signature = base64(HMAC-SHA256(timestamp + body, secret key)).
    The body must be the bytes exactly as received."""
    if not timestamp or not signature or not secret:
        return False
    digest = hmac.new(secret.encode(), timestamp.encode() + body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, signature.strip())


def parse_webhook_body(body: bytes, content_type: str) -> dict[str, Any]:
    """The signed raw body as a dict. Cashfree's webhook overview says JSON, while the Payment Link page says 'form data',
    so both are accepted: JSON, or url-encoded fields whose names use brackets (data[order][transaction_status]=SUCCESS).
    Anything else, or a malformed body, raises ValueError. Call this only AFTER verify_webhook_signature passed."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype == "application/x-www-form-urlencoded":
        root: dict[str, Any] = {}
        for key, value in parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True):
            path = re.findall(r"[^\[\]]+", key)
            if not path:
                raise ValueError("empty form field name")
            node = root
            for part in path[:-1]:
                node = node.setdefault(part, {})
                if not isinstance(node, dict):
                    raise ValueError("form field names conflict")
            if isinstance(node.get(path[-1]), dict):
                raise ValueError("form field names conflict")
            node[path[-1]] = value
        return root
    if ctype in ("", "application/json") or ctype.endswith("+json"):
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("webhook JSON is not an object")
        return data
    raise ValueError(f"unsupported webhook content type: {ctype or 'none'}")


@dataclass(frozen=True)
class PaymentEvent:
    kind: str  # paid | partial | expired | cancelled
    payment_link_id: str
    booking_id: str
    payment_id: str = ""
    amount_rupees: int = 0


def parse_event(payload: dict[str, Any]) -> PaymentEvent | None:
    """PAYMENT_LINK_EVENT -> PaymentEvent. Paid only when link_status is PAID and data.order.transaction_status is
    SUCCESS. PARTIALLY_PAID is 'partial' (never paid). EXPIRED and CANCELLED end the hold. Anything else -> None."""
    if payload.get("type") != "PAYMENT_LINK_EVENT":
        return None
    data = payload.get("data") or {}
    order = data.get("order") or {}
    link_id = str(data.get("link_id") or "")  # our id (cf_link_id is Cashfree's own and is not used)
    if not link_id:
        return None
    booking_id = link_id.rsplit("-", 1)[0]  # drop the random suffix added in create_payment_link
    link_status = str(data.get("link_status") or "").upper()  # PAID | PARTIALLY_PAID | EXPIRED | CANCELLED
    tx = str(order.get("transaction_status") or "").upper()  # SUCCESS for a paid order
    amount = int(float(data.get("link_amount_paid") or 0))  # a string such as "55.00" in the docs' example
    if link_status == "PAID" and tx == "SUCCESS":
        kind = "paid"
    elif link_status == "PARTIALLY_PAID":
        kind = "partial"  # money came in, not the whole advance: never a paid booking
    elif link_status == "EXPIRED":
        kind = "expired"
    elif link_status == "CANCELLED":
        kind = "cancelled"
    else:
        return None  # PAID without a SUCCESS order, or a status we do not know: ignored
    return PaymentEvent(kind, link_id, booking_id, str(order.get("transaction_id") or ""), amount)

"""Kanthalloor package bookings: from the guest's approval to a verified payment.

Amounts come only from packages.quote (the saved configuration). Units come only from db.reserve_package, which holds
them in one transaction. Payment uses the real Cashfree client only (require_provider): the link carries the package
booking id, and a booking is confirmed only by a signed provider event (handle_event) or a verified provider status
check, never by a guest message.

Concurrency: every change to one booking runs under a database lease (repo.lease), and every guest's confirmation runs
under a lease for that guest. Leases live in the database, so they hold across processes and restarts, not only inside
one process. The database also refuses a second open booking for the same guest and stay dates.
Room bookings and bot.mark_paid are not touched.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from typing import Any

from app.resort import packages
from app.resort.agent import glimpse
from app.resort.db import DuplicatePackageBooking, LeaseBusy, SoldOut
from app.resort.payments import CashfreePayments, PaymentError

log = logging.getLogger(__name__)

PREFIX = "PB"
PAID_MESSAGE = ("Payment received. Your package booking {id} is confirmed for {check_in} to {check_out}. "
                "Balance at check-in: {balance}.")
LEASE_WAIT_S = 15.0  # how long a request waits for another request on the same booking or guest (technical, not business)
OPEN_LINK = "created"  # Cashfree's status of a link nobody has paid yet
CLOSED_LINKS = ("expired", "cancelled")  # Cashfree's statuses of a link that can no longer be paid
# Cashfree's API refuses a link that expires sooner than this (its documented minimum; not verified against the live API
# here). The owner's link time is enforced by this application: the hold ends, and the link is closed, at that time.
RAZORPAY_MIN_EXPIRY_MINUTES = 15


class RenewalBlocked(PaymentError):
    """Renewal stopped: the old link could not be checked or closed, or a payment on it could not be confirmed. Nothing was
    created and the guest is not sent a new link. The team has been alerted (alert)."""


def is_package_id(booking_id: str) -> bool:
    return booking_id.startswith(PREFIX + "-")


def require_provider(bot: Any) -> None:
    """Package payment links come only from the real Cashfree client. With no keys the mock would hand guests a fake
    link, so this refuses instead (PaymentError: the caller alerts the team and offers no link)."""
    if not isinstance(bot.payments, CashfreePayments):
        raise PaymentError("Cashfree is not configured: no package payment link can be made")


def is_live(pb: dict[str, Any], now: datetime) -> bool:
    """A hold whose time has not run out yet (its link is still valid to pay)."""
    expires = pb.get("hold_expires_at")
    return pb.get("status") == "hold" and bool(expires) and datetime.fromisoformat(expires) > now


def link_minutes(prop: Any) -> int:
    """The owner's payment-link time from the dashboard. Missing or invalid = refused (never a default)."""
    value = getattr(prop, "package_link_minutes", None)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise packages.PackageError("the payment link time (minutes) is not set for this property in the dashboard")
    return value


def _snapshot_minutes(pb: dict[str, Any]) -> int:
    """The link time saved WITH this booking, so a later dashboard change never moves an existing booking."""
    value = pb.get("link_minutes")
    if not isinstance(value, int) or value < 1:
        raise packages.PackageError(f"booking {pb.get('id')} has no saved payment link time")
    return value


def _booking_lease(bot: Any, booking_id: str, wait_s: float = LEASE_WAIT_S):
    return bot.repo.lease(f"pb:{booking_id}", wait_s=wait_s)


def _stay_capacity(prop: Any, pb: dict[str, Any]) -> tuple[dict[str, Any], int, int, int]:
    doc = packages.doc_of(prop)
    stay = packages.stay_for(doc, pb["stay_id"])
    if stay is None:
        raise packages.PackageError("the stay type is switched off or removed")
    units, lo, hi = packages.capacity(stay)
    return stay, units, lo, hi


# ----------------------------------------------------------------------------- staff alerts (recorded, never silent)

def _redact(text: object) -> str:
    """An error text with the WhatsApp access token removed, short enough to read in the dashboard."""
    out = str(text)
    token = os.environ.get("RESORT_WHATSAPP_ACCESS_TOKEN", "").strip().strip("\"'")
    if token:
        out = out.replace(token, "[redacted]")
    return out[:200]


def alert(bot: Any, prop_or_id: Any, text: str, booking_id: str = "") -> str:
    """Message the property's own staff numbers (never a global fallback). The outcome is stored and shown on the
    dashboard: 'sent', 'partial', 'failed' or 'no_recipient'. Returns that outcome."""
    property_id = getattr(prop_or_id, "id", prop_or_id)
    prop = prop_or_id if hasattr(prop_or_id, "staff_numbers") else bot.repo.get_property(property_id)
    numbers = list(prop.staff_numbers) if prop is not None else []
    if not numbers:
        status, detail = "no_recipient", "no staff WhatsApp number is set for this property"
    else:
        failures = []
        for number in numbers:
            try:
                bot.wa.send_text(number, text)
            except Exception as exc:  # the failure is recorded below, never hidden
                failures.append(_redact(f"...{number[-4:]}: {type(exc).__name__}: {exc}"))
        if not failures:
            status, detail = "sent", f"{len(numbers)} recipient(s)"
        else:
            status = "failed" if len(failures) == len(numbers) else "partial"
            detail = "; ".join(failures)
    bot.repo.add_package_alert(property_id, booking_id, status, detail, text, bot.clock.now())
    if status != "sent":
        log.error("Package staff alert %s not delivered (%s): %s", booking_id or property_id, status, detail)
    return status


# ----------------------------------------------------------------------------- create, pay

def create(bot: Any, prop: Any, pkg: dict[str, Any], stay: dict[str, Any], *, phone: str, guest_name: str,
           check_in: date, check_out: date, adults: int, bbq_kg: int, now: datetime, contact: str = "",
           companion_of: str | None = None) -> dict[str, Any]:
    """Hold the units and store the booking. PackageError = configuration; SoldOut = not enough units. `phone` is the
    WhatsApp number of the chat (the one enquiry, lookups and messages use); `contact` is the mobile the guest typed."""
    q = packages.quote(packages.doc_of(prop), prop, pkg, stay, adults, bbq_kg)
    units, lo, hi = packages.capacity(stay)
    minutes = link_minutes(prop)  # refused before any unit is held when the owner has not set it
    pb: dict[str, Any] = {
        "id": packages.new_id(PREFIX), "property_id": prop.id, "stay_id": stay["id"], "status": "hold",
        "phone": phone, "contact_mobile": contact, "companion_of": companion_of, "guest_name": guest_name, "check_in": check_in.isoformat(), "check_out": check_out.isoformat(),
        "nights": pkg["nights"], "adults": adults, "package_id": pkg["id"], "package_name": pkg["name"],
        "stay_name": stay["name"], **q, "units": [], "occupancy": [],
        "link_minutes": minutes, "hold_expires_at": (now + timedelta(minutes=minutes)).isoformat(),
        "payment_link_id": "", "payment_link_url": "",
        "payment_id": "", "paid_amount": 0, "paid_at": None, "created_at": now.isoformat(),
        "updated_at": now.isoformat(), "history": ["held"], "superseded_links": [],
    }
    bot.repo.reserve_package(pb, now, units, lo, hi, stay["name"])
    return pb


def start_payment(bot: Any, prop: Any, pb: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A Cashfree link for the advance, tied to this booking. A failed link releases the units (status 'failed')."""
    require_provider(bot)
    link_for = max(timedelta(minutes=_snapshot_minutes(pb)), timedelta(minutes=RAZORPAY_MIN_EXPIRY_MINUTES))
    expire_by = int((now + link_for).timestamp())  # the hold ends at the saved minutes; Cashfree's own expiry is no sooner
    description = (f"{prop.name}: {pb['package_name']} ({pb['stay_name']}), "
                   f"{date.fromisoformat(pb['check_in']):%d %b} to {date.fromisoformat(pb['check_out']):%d %b}")
    bot.repo.guard()  # a lost lease makes no link
    try:
        link = bot.payments.create_payment_link(pb["advance"], pb["id"], pb["guest_name"], pb["phone"], description,
                                                expire_by)
    except PaymentError as exc:
        log.error("Package payment link failed for %s: %s", pb["id"], exc)
        pb["status"], pb["updated_at"] = "failed", now.isoformat()
        pb["history"].append("payment link failed")
        bot.repo.save_package_booking(pb)
        raise
    pb["payment_link_id"], pb["payment_link_url"] = link.id, link.url
    pb["updated_at"] = now.isoformat()
    pb["history"].append(f"payment link {link.id}")
    bot.repo.save_package_booking(pb)
    return pb


def confirm(bot: Any, prop: Any, pkg: dict[str, Any], stay: dict[str, Any], *, phone: str, guest_name: str,
            check_in: date, check_out: date, adults: int, bbq_kg: int, now: datetime,
            contact: str = "", companion_of: str | None = None) -> tuple[dict[str, Any], bool]:
    """The guest said yes. Returns (booking, reused). Under the guest's lease, an open booking for these dates is renewed
    or its open link sent again, so a second 'yes' never makes a second booking or link. Otherwise a new hold and link.
    Raises PackageError, SoldOut, PaymentError, RenewalBlocked or LeaseBusy."""
    with bot.repo.lease(f"pkgconfirm:{phone}", wait_s=LEASE_WAIT_S):
        existing = bot.repo.find_open_package(prop.id, phone, stay["id"], check_in.isoformat(), check_out.isoformat(),
                                              companion_of=companion_of)
        if existing is not None:
            if existing["status"] == "paid":
                return existing, True
            if contact and existing.get("contact_mobile") != contact:  # the mobile the guest gave now is the contact
                existing["contact_mobile"] = contact
                bot.repo.save_package_booking(existing)
            reused = existing["status"] == "hold" and is_live(existing, now) and bool(existing.get("payment_link_url"))
            return renew(bot, prop, existing, now), reused
        require_provider(bot)  # refused before any unit is held when there is no real provider
        pb = create(bot, prop, pkg, stay, phone=phone, guest_name=guest_name, check_in=check_in, check_out=check_out,
                    adults=adults, bbq_kg=bbq_kg, now=now, contact=contact, companion_of=companion_of)
        return start_payment(bot, prop, pb, now), False


# ----------------------------------------------------------------------------- renewal

def renew(bot: Any, prop: Any, pb: dict[str, Any], now: datetime) -> dict[str, Any]:
    """An unpaid booking whose link ran out: the SAME booking gets a fresh hold and a new link, but only after the old link
    is verified: checked unpaid (or already closed), then closed and confirmed closed. Any failure stops (RenewalBlocked),
    alerts the team and changes nothing. A paid link confirms the booking with the amount Cashfree reports. A live hold
    whose link is still open keeps that link."""
    require_provider(bot)
    with _booking_lease(bot, pb["id"]):
        return _renew_locked(bot, prop, bot.repo.get_package_booking(pb["id"]) or pb, now)


def _block(bot: Any, pb: dict[str, Any], reason: str, now: datetime) -> RenewalBlocked:
    """Record and alert a stopped renewal; the booking itself stays as it is."""
    pb["history"].append(f"{now:%d %b %H:%M} renewal stopped: {reason}")
    pb["updated_at"] = now.isoformat()
    bot.repo.save_package_booking(pb)
    alert(bot, pb["property_id"], f"Package booking {pb['id']} (guest {pb.get('guest_name') or 'unnamed'}): renewal "
                                  f"stopped because {reason}. No new payment link was sent. Check Cashfree before the "
                                  f"guest pays.", pb["id"])
    return RenewalBlocked(reason)


def _renew_locked(bot: Any, prop: Any, pb: dict[str, Any], now: datetime) -> dict[str, Any]:
    old = pb.get("payment_link_id") or ""
    if old:
        try:
            status = bot.payments.link_status(old)
        except PaymentError as exc:
            raise _block(bot, pb, f"Cashfree could not be checked for link {old} ({exc})", now) from exc
        if status.get("paid"):
            outcome = mark_paid(bot, pb["id"], old, str(status.get("payment_id", "")),
                                int(status.get("amount_paid") or 0), now)
            if outcome not in ("paid", "already paid"):  # mismatch or manual case: mark_paid has told the team
                raise RenewalBlocked(f"the paid link was not confirmed ({outcome})")
            return bot.repo.get_package_booking(pb["id"])
        if pb["status"] == "hold" and is_live(pb, now) and status.get("status") == OPEN_LINK:
            return pb  # the open link is still valid: the guest is sent the same one
        if status.get("status") not in CLOSED_LINKS:  # still payable (or unknown): it must be closed before a new one
            bot.repo.guard()  # a lost lease closes nothing and makes no new link
            try:
                bot.payments.close_link(old)
            except PaymentError as exc:
                raise _block(bot, pb, f"the old link {old} could not be confirmed closed ({exc})", now) from exc
        pb.setdefault("superseded_links", []).append(old)  # a payment on it later is never confirmed (mark_paid)
    stay, units, lo, hi = _stay_capacity(prop, pb)
    pb["status"], pb["updated_at"] = "hold", now.isoformat()
    pb["hold_expires_at"] = (now + timedelta(minutes=_snapshot_minutes(pb))).isoformat()  # the booking's own saved time
    bot.repo.reserve_package(pb, now, units, lo, hi, stay["name"])
    pb["history"].append("renewed")
    return start_payment(bot, prop, pb, now)


# ----------------------------------------------------------------------------- payments

def mark_paid(bot: Any, booking_id: str, link_id: str, payment_id: str, amount: int, now: datetime) -> str:
    """A verified successful payment. Callers hold the booking's lease. Idempotent. Confirmed only when the amount is the
    stored advance AND the link is the booking's current link; anything else is left for the team (never confirmed)."""
    pb = bot.repo.get_package_booking(booking_id)
    if pb is None:
        return "unknown package booking"
    if link_id != pb.get("payment_link_id"):  # an old or unknown link: money may have moved, but never on its word alone
        return _manual(bot, pb, payment_id, amount, now, f"it came on link {link_id or 'unknown'}, which is not this "
                                                          f"booking's current link")
    if pb["status"] == "paid":
        return "already paid"
    if pb["status"] == "cancelled":
        return _manual(bot, pb, payment_id, amount, now, "the booking was cancelled by the owner")
    if amount != pb["advance"]:
        log.error("Package %s: paid %s but the advance is %s; not confirmed", booking_id, amount, pb["advance"])
        alert(bot, pb["property_id"], f"Package booking {booking_id}: a payment of {amount:,} does not match the advance "
                                      f"{pb['advance']:,}. Nothing was confirmed; check it in Cashfree.", booking_id)
        return "amount mismatch"
    late_conflict = False
    if pb["status"] != "hold":  # the hold ran out before the money came: take the same units again if still free
        prop = bot.repo.get_property(pb["property_id"])
        try:
            pb["status"] = "hold"
            stay, units, lo, hi = _stay_capacity(prop, pb)
            bot.repo.reserve_package(pb, now, units, lo, hi, stay["name"])
        except (SoldOut, packages.PackageError, DuplicatePackageBooking):
            late_conflict = True
            pb["units"], pb["occupancy"] = [], []
    pb.update(status="paid", paid_amount=amount, payment_id=payment_id, paid_at=now.isoformat(), updated_at=now.isoformat())
    pb["history"].append(f"paid {amount:,} ({payment_id or 'no payment id'})")
    bot.repo.save_package_booking(pb)
    _close_enquiry(bot, pb)  # the paid stay is over: the guest's next request starts a NEW enquiry (no old place or dates)
    if late_conflict:
        alert(bot, pb["property_id"], f"Package booking {booking_id} is paid, but its units were taken after the hold ran "
                                      f"out. Call the guest.", booking_id)
    else:
        text = glimpse.text_or_failure(bot, booking_id, lambda: glimpse.package_text(bot, pb))  # once: only on the first payment
        if not _send(bot, pb["phone"], text):
            alert(bot, pb["property_id"], f"Package booking {booking_id} is PAID, but the confirmation could not be sent "
                                          f"to the guest. Message them yourself.", booking_id)
    return "paid"


def end_companion(bot: Any, pb: dict[str, Any]) -> None:
    """A companion's booking has ended (paid, expired or cancelled): its companion record is removed, so the guest's next
    message is the chat's own again. A companion record for another booking is left alone."""
    from app.resort.agent.state import clear_companion
    if pb.get("companion_of"):
        clear_companion(bot.repo, pb["phone"], pb["id"])


def _close_enquiry(bot: Any, pb: dict[str, Any]) -> None:
    """Same as the room bookings (agent/late_pay.py): location, dates, adults and stay are cleared; the chat's name and
    number stay. Keyed by the chat's number, which is the package booking's phone."""
    from app.resort.agent.state import Enquiry
    if pb.get("companion_of"):  # a companion's booking is paid: only its own record goes; the paid enquiry is untouched
        end_companion(bot, pb)
        return
    enq = Enquiry.load(bot.repo, pb["phone"])
    Enquiry(language=enq.language, closed_booking=pb["id"]).save(bot.repo, pb["phone"])


def _manual(bot: Any, pb: dict[str, Any], payment_id: str, amount: int, now: datetime, reason: str) -> str:
    """A payment that is NOT confirmed automatically: the booking stays as it is and the team resolves it by hand."""
    pb["history"].append(f"{now:%d %b %H:%M} payment {amount:,} ({payment_id or 'no id'}) not confirmed: {reason}")
    pb["updated_at"] = now.isoformat()
    bot.repo.save_package_booking(pb)
    log.error("Package %s: payment %s of %s not confirmed (%s)", pb["id"], payment_id, amount, reason)
    alert(bot, pb["property_id"], f"Package booking {pb['id']}: a payment of {amount:,} (payment {payment_id or 'unknown'}) "
                                  f"was NOT confirmed because {reason}. Check it in Cashfree and resolve it by hand.", pb["id"])
    return "needs manual resolution"


def handle_event(bot: Any, event: Any, now: datetime) -> str:
    """A signed Cashfree event for a package booking, under the booking's lease. paid confirms (idempotent); failed keeps
    the hold; expired / cancelled ends the hold of that link. If the lease cannot be had, the team is told."""
    try:
        with _booking_lease(bot, event.booking_id):
            if event.kind == "paid":
                return mark_paid(bot, event.booking_id, event.payment_link_id, event.payment_id, event.amount_rupees, now)
            pb = bot.repo.get_package_booking(event.booking_id)
            if pb is None:
                return "unknown package booking"
            if event.kind == "failed":
                pb["history"].append("payment attempt failed; link still open")
                bot.repo.save_package_booking(pb)
                return "failed attempt noted"
            if pb["status"] == "hold" and pb.get("payment_link_id") == event.payment_link_id:
                pb["status"], pb["updated_at"] = "expired", now.isoformat()
                pb["history"].append(f"link {event.kind}: hold released")
                bot.repo.save_package_booking(pb)
                end_companion(bot, pb)
            return f"link {event.kind}"
    except LeaseBusy:  # never dropped silently: the developer is told to check it in Cashfree
        from app.resort.agent import alerts  # technical: the developer channel
        alerts.dev_alert(bot, f"A Cashfree {event.kind} event for package booking {event.booking_id} could not be "
                              "processed (lease busy). Check it in Cashfree.")
        return "busy: developer told"


# ----------------------------------------------------------------------------- holds, cancel

def release_holds(bot: Any, now: datetime) -> int:
    """Holds whose time ran out. Units are released only once the link is resolved: a payment found is confirmed
    (mark_paid); an open link is closed and Cashfree's closure confirmed; only then the booking becomes 'expired'
    (renewable). If Cashfree cannot be asked or the close is not confirmed, the hold stays and the team is told once.
    Each booking is worked on under its own lease; a busy booking is left for the next sweep."""
    released = 0
    for booking_id in bot.repo.package_holds_due(now):
        try:
            with _booking_lease(bot, booking_id, wait_s=0):
                pb = bot.repo.get_package_booking(booking_id)
                if pb is None or pb["status"] != "hold":
                    continue
                if pb.get("payment_link_id"):
                    try:
                        status = bot.payments.link_status(pb["payment_link_id"])
                        if status.get("paid"):
                            mark_paid(bot, booking_id, pb["payment_link_id"], str(status.get("payment_id", "")),
                                      int(status.get("amount_paid") or 0), now)
                            continue
                        if status.get("status") not in CLOSED_LINKS:
                            bot.repo.guard()
                            bot.payments.close_link(pb["payment_link_id"])
                    except PaymentError as exc:
                        _defer_release(bot, pb, f"its payment link could not be confirmed closed ({exc})", now)
                        continue
                if (expired := bot.repo.expire_package_hold(booking_id, now)) is not None:
                    end_companion(bot, expired)
                    released += 1
        except LeaseBusy:
            continue
        except Exception:  # one booking's failure never stops the sweep for the others; it is logged
            log.exception("Package hold %s could not be released this sweep", booking_id)
    return released


def _defer_release(bot: Any, pb: dict[str, Any], reason: str, now: datetime) -> None:
    """The units stay held. The team is told once per booking, not on every sweep."""
    if any("release deferred" in entry for entry in pb["history"]):
        return
    pb["history"].append(f"{now:%d %b %H:%M} release deferred: {reason}")
    pb["updated_at"] = now.isoformat()
    bot.repo.save_package_booking(pb)
    from app.resort.agent import alerts  # technical: the developer gets the exact reason
    alerts.dev_alert(bot, f"Package booking {pb['id']}: its hold cannot be released because {reason}. The units stay "
                          "held until the payment link is checked in Cashfree.")


def cancel(bot: Any, pb_id: str, now: datetime) -> str:
    """Cancel an unpaid package booking and release its units. A paid one is refused: its refund is not handled here."""
    with _booking_lease(bot, pb_id):
        pb = bot.repo.get_package_booking(pb_id)
        if pb is None:
            return "unknown package booking"
        if pb["status"] == "paid":
            return "paid bookings cannot be cancelled here; refund it outside the system first"
        if pb.get("payment_link_id") and pb["status"] == "hold":
            bot.repo.guard()
            try:
                bot.payments.cancel_link(pb["payment_link_id"])
            except PaymentError as exc:
                log.warning("Could not close the link of cancelled package %s: %s", pb_id, exc)
                alert(bot, pb["property_id"], f"Package booking {pb_id} was cancelled, but its payment link "
                                              f"{pb['payment_link_id']} could not be closed ({exc}). Close it in Cashfree "
                                              f"so it cannot be paid.", pb_id)
        pb.update(status="cancelled", updated_at=now.isoformat(), units=[], occupancy=[])
        pb["history"].append("cancelled by the owner")
        bot.repo.save_package_booking(pb)
        end_companion(bot, pb)
        return "cancelled"


def _send(bot: Any, phone: str, text: str) -> bool:
    """True when the text went out. A failure never undoes a confirmed payment, but the caller tells the team."""
    try:
        bot.wa.send_text(phone, text)
        return True
    except Exception:
        log.exception("Could not send the package message")
        return False

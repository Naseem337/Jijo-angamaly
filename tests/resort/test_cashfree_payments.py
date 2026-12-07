"""Cashfree payment links: request shape, link_id rules, the PAYMENT_LINK_EVENT parser and the signature check.

No network: httpx.MockTransport answers the API calls. The secrets here are fake test values."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx
import pytest

from app.resort.payments import (CashfreePayments, PaymentError, parse_event, parse_webhook_body,
                                 verify_webhook_signature)

FAKE_SECRET = "test-secret-not-real"


def _paid_event(link_status: str = "PAID", order_status: str = "SUCCESS", link_id: str = "RB-1D9E49-a1b2c3") -> dict:
    return {"type": "PAYMENT_LINK_EVENT", "version": 1, "data": {
        "cf_link_id": 123, "link_id": link_id, "link_status": link_status, "link_amount": "200.00",
        "link_amount_paid": "200.00", "link_partial_payments": False,
        "order": {"order_amount": 200.0, "order_id": "order_1", "transaction_id": 987,
                  "transaction_status": order_status}}}


def test_signature_is_base64_hmac_of_timestamp_plus_raw_body():
    body = json.dumps(_paid_event()).encode()
    ts = "1767225600"
    good = base64.b64encode(hmac.new(FAKE_SECRET.encode(), ts.encode() + body, hashlib.sha256).digest()).decode()
    assert verify_webhook_signature(body, ts, good, FAKE_SECRET)
    assert not verify_webhook_signature(body + b" ", ts, good, FAKE_SECRET)       # body changed by one byte
    assert not verify_webhook_signature(body, "1767225601", good, FAKE_SECRET)    # timestamp changed
    assert not verify_webhook_signature(body, None, good, FAKE_SECRET)            # header missing
    assert not verify_webhook_signature(body, ts, None, FAKE_SECRET)              # header missing


def test_form_data_webhook_is_signed_on_raw_bytes_and_parses_to_the_same_event():
    # the Payment Link page says 'form data': bracketed fields are rebuilt into the same nested shape as the JSON
    form = (b"type=PAYMENT_LINK_EVENT&version=1&data[link_id]=RB-1D9E49-a1b2c3&data[link_status]=PAID"
            b"&data[link_amount_paid]=200.00&data[order][transaction_id]=987&data[order][transaction_status]=SUCCESS")
    ts = "1767225600"
    sig = base64.b64encode(hmac.new(FAKE_SECRET.encode(), ts.encode() + form, hashlib.sha256).digest()).decode()
    assert verify_webhook_signature(form, ts, sig, FAKE_SECRET)
    assert not verify_webhook_signature(form.replace(b"PAID", b"SUCCESS"), ts, sig, FAKE_SECRET)  # edited bytes fail
    event = parse_event(parse_webhook_body(form, "application/x-www-form-urlencoded"))
    assert event is not None and event.kind == "paid" and event.booking_id == "RB-1D9E49" and event.amount_rupees == 200
    with pytest.raises(ValueError):  # a malformed form or an unknown content type is refused, never guessed at
        parse_webhook_body(b"data[link_id", "application/x-www-form-urlencoded")
    with pytest.raises(ValueError):
        parse_webhook_body(form, "multipart/form-data; boundary=x")


def test_paid_needs_link_paid_and_order_success_and_strips_the_suffix():
    event = parse_event(_paid_event())
    assert event is not None and event.kind == "paid"
    assert event.booking_id == "RB-1D9E49" and event.payment_link_id == "RB-1D9E49-a1b2c3"
    assert event.amount_rupees == 200 and event.payment_id == "987"
    assert parse_event(_paid_event(order_status="PENDING")) is None  # PAID without a SUCCESS order is ignored


def test_partially_paid_is_never_paid():
    event = parse_event(_paid_event(link_status="PARTIALLY_PAID", order_status="SUCCESS"))
    assert event is not None and event.kind == "partial"


def test_expired_and_cancelled_end_the_hold():
    assert parse_event(_paid_event(link_status="EXPIRED", order_status="")).kind == "expired"
    assert parse_event(_paid_event(link_status="CANCELLED", order_status="")).kind == "cancelled"
    assert parse_event({"type": "PAYMENT_LINK_EVENT", "data": {"link_status": "ACTIVE"}}) is None


def test_create_sends_the_documented_request_and_stores_link_url():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["headers"] = str(request.url), request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"link_id": seen["body"]["link_id"], "link_url": "https://pay.example/x",
                                         "link_status": "ACTIVE"})

    client = CashfreePayments("app-id-test", FAKE_SECRET, "sandbox", http=httpx.Client(transport=httpx.MockTransport(handler)),
                              notify_url="https://app.example/resort/cashfree/webhook")
    link = client.create_payment_link(1000, "RB-1D9E49", "Test Guest", "+91 98765 43210", "Stay", 0)
    assert seen["body"]["link_meta"]["notify_url"] == "https://app.example/resort/cashfree/webhook"
    assert seen["url"] == "https://sandbox.cashfree.com/pg/links"
    assert seen["headers"]["x-api-version"] == "2026-01-01"
    body = seen["body"]
    assert body["link_amount"] == 1000.0 and body["link_currency"] == "INR"
    assert body["customer_details"]["customer_phone"] == "9876543210"
    assert body["link_notify"] == {"send_sms": False, "send_email": False}
    assert len(body["link_id"]) <= 50 and link.url == "https://pay.example/x" and link.id == body["link_id"]


def test_link_id_over_50_characters_is_refused_before_any_request():
    calls = []
    client = CashfreePayments("app-id-test", FAKE_SECRET, "sandbox",
                              http=httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))))
    with pytest.raises(PaymentError):
        client.create_payment_link(1000, "X" * 45, "Guest", "9876543210", "Stay", 0)
    assert calls == []

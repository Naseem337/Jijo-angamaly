"""Kanthalloor package payments and inventory: the ten safety rules from the production-readiness review.

Cashfree is the real CashfreePayments client against cashfree_fake.FakeCashfree (no network, no keys, no money).
Concurrency tests open a second database connection on the same file, which is how a second process sees the database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.resort import package_booking, packages, web
from app.resort.config import load_resort_config
from app.resort.db import ResortRepo, SoldOut
from app.resort.flow import BookingBot
from app.resort.payments import PaymentEvent
from cashfree_fake import FakeCashfree
from test_bot import GUEST, STAFF, world  # noqa: F401  (fixture)
from test_kanthalloor_packages import CI, CO, book, call, prop, setup

WEBHOOK = "/resort/cashfree/webhook"
CASHFREE_SECRET = "whsec"  # the test secret; the route reads CASHFREE_SECRET_KEY
TENT_ADVANCE = 3400  # Tent, 2 adults, 2 nights: 2 x 3,400 = 6,800 at 50 %


# ----------------------------------------------------------------------------- helpers

def enquire(w):
    """The guest asks for the Tent for two nights. The stay question still goes first (owner, 2026-12-16); the answer
    'tent' picks it and next_step is confirm_stay."""
    call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": CI.isoformat(), "check_out": CO.isoformat(),
                               "adults": 2, "stay_type": "Tent"}, said="Kanthalloor 10 nov to 12 nov 2 persons tent")
    return call(w, "update_enquiry", {"stay_type": "Tent"}, said="tent")


def confirm(w):
    return call(w, "confirm_package", {"guest_name": "Asha", "mobile": "+919000000001"})


def with_staff(w) -> None:
    """The team's number on the property, so alerts have a recipient (FakeWA records what is sent)."""
    w.repo.save_property(replace(prop(w), staff_numbers=[STAFF]))


def with_real_cashfree(w, delay: float = 0.0) -> FakeCashfree:
    setup(w)
    fake = FakeCashfree(delay)
    w.bot.payments = fake.provider()
    return fake


def with_real_railway(w, delay: float = 0.0) -> FakeCashfree:
    """Kanthalloor set up with the real provider client and NO staff number on the property."""
    return with_real_cashfree(w, delay)


def with_real_railway_and_staff(w, delay: float = 0.0) -> FakeCashfree:
    fake = with_real_cashfree(w, delay)
    with_staff(w)
    return fake


def open_booking(w, fake: FakeCashfree):
    """An unpaid booking with its link, as after the guest's first 'yes'."""
    pb = package_booking.start_payment(w.bot, prop(w), book(w, "Tent"), w.clock.now())
    return pb, pb["payment_link_id"]


def expire(w, pb_id: str) -> None:
    """The hold ran out (what the sweep leaves behind)."""
    pb = w.repo.get_package_booking(pb_id)
    pb["status"] = "expired"
    w.repo.save_package_booking(pb)


def second_process(w, fake: FakeCashfree):
    """Another process: its own bot and its own database connection to the same file."""
    path = w.repo._db.execute("PRAGMA database_list").fetchone()["file"]
    repo = ResortRepo(path)
    bot = BookingBot(load_resort_config(), repo, w.wa, w.pay, w.clock, llm=lambda: w.llm)
    bot.payments = fake.provider()
    return SimpleNamespace(repo=repo, bot=bot, clock=w.clock, wa=w.wa, pay=w.pay, p2=w.p2, llm=w.llm)


def signed_headers(body: bytes, timestamp: str = "1767225600", secret: str = CASHFREE_SECRET) -> dict[str, str]:
    """Cashfree's headers: base64(HMAC-SHA256(timestamp + raw body, secret))."""
    digest = hmac.new(secret.encode(), timestamp.encode() + body, hashlib.sha256).digest()
    return {"x-webhook-timestamp": timestamp, "x-webhook-signature": base64.b64encode(digest).decode()}


def paid_event(pb_id: str, link: str, amount_rupees: int, payment_id: str = "pay_9") -> bytes:
    """A Cashfree PAYMENT_LINK_EVENT for a paid link (our link id is the booking id plus a suffix)."""
    return json.dumps({"type": "PAYMENT_LINK_EVENT", "version": 1, "data": {
        "link_id": link, "link_status": "PAID", "link_amount": f"{amount_rupees}.00",
        "link_amount_paid": f"{amount_rupees}.00",
        "order": {"order_amount": amount_rupees, "transaction_id": payment_id, "transaction_status": "SUCCESS"}}}).encode()


def webhook_client(w) -> TestClient:
    app = FastAPI()
    app.include_router(web.router)
    app.state.resort = SimpleNamespace(bot=w.bot)
    return TestClient(app)


def guest_texts(w) -> list[str]:
    return [text for to, kind, text in w.wa.sent if to == GUEST and kind == "text"]


# ----------------------------------------------------------------------------- 1-2: renewal and link cancellation

def test_1_a_failed_cancel_of_the_old_link_blocks_the_replacement_link(world):
    w = world
    fake = with_real_railway_and_staff(w)
    pb, old = open_booking(w, fake)
    expire(w, pb["id"])
    fake.fail_close = True  # Razorpay does not confirm the old link closed
    with pytest.raises(package_booking.RenewalBlocked):
        package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), w.clock.now())
    after = w.repo.get_package_booking(pb["id"])
    assert after["status"] == "expired" and after["payment_link_id"] == old  # booking and units unchanged
    assert len(fake.created) == 1 and fake.cancelled == []  # no replacement link was made
    alert = w.repo.list_package_alerts(w.p2.id)[0]
    assert alert["status"] == "sent" and alert["booking_id"] == pb["id"]
    assert "could not be confirmed closed" in alert["text"]  # the reason, with the booking reference


def test_2_a_confirmed_cancel_allows_a_safe_renewal_of_the_same_booking(world):
    w = world
    fake = with_real_railway_and_staff(w)
    pb, old = open_booking(w, fake)
    expire(w, pb["id"])
    renewed = package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), w.clock.now())
    assert renewed["id"] == pb["id"] and renewed["status"] == "hold"
    assert renewed["payment_link_id"] != old and fake.cancelled == [old]
    assert len(fake.created) == 2 and old in renewed["superseded_links"]


# ----------------------------------------------------------------------------- 3-4: concurrency across processes

def test_3_simultaneous_confirmations_from_two_processes_make_one_booking_and_one_link(world, monkeypatch):
    w = world
    fake = with_real_railway_and_staff(w, delay=0.3)  # slow link creation: the other 'yes' arrives meanwhile
    monkeypatch.setattr(BookingBot, "_guest_lock", classmethod(lambda cls, phone: nullcontext()))  # only the database guards
    enquire(w)
    other = second_process(w, fake)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(confirm, w), pool.submit(confirm, other)]:
            future.result()
    assert len(w.repo.list_package_bookings(w.p2.id)) == 1
    assert len(fake.created) == 1 and fake.cancelled == []


def test_4_concurrent_inventory_allocation_across_processes_cannot_oversell(world):
    w = world
    setup(w)  # A-Frame: 3 units, 2-3 adults each
    p = prop(w)
    doc = packages.doc_of(p)
    pkg, stay = packages.package_for(doc, 2), packages.stay_for(doc, "A-Frame")
    repos = [ResortRepo(w.repo._db.execute("PRAGMA database_list").fetchone()["file"]) for _ in range(4)]

    def attempt(i: int) -> str:
        bot = SimpleNamespace(repo=repos[i], config=w.bot.config)
        try:
            package_booking.create(bot, p, pkg, stay, phone=f"+91900000{i:04d}", guest_name="Guest", check_in=CI,
                                   check_out=CO, adults=3, bbq_kg=0, now=w.clock.now())
            return "held"
        except SoldOut:
            return "sold out"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, range(4)))
    assert outcomes.count("held") == 3 and outcomes.count("sold out") == 1  # three units, never four
    assert len(w.repo.list_package_bookings(w.p2.id)) == 3


# ----------------------------------------------------------------------------- 5-6: staff alerts

def test_5_missing_staff_contacts_are_recorded_as_no_recipient(world):
    w = world
    fake = with_real_railway(w)  # the property has no staff number
    enquire(w)
    confirm(w)
    alerts = w.repo.list_package_alerts(w.p2.id)
    assert alerts and alerts[0]["status"] == "no_recipient"  # never reported as delivered
    assert not any(to == STAFF for to, _, _ in w.wa.sent)
    assert len(fake.created) == 1  # the booking itself is unaffected


def test_6_a_failed_staff_alert_is_recorded_as_failed_and_the_token_is_not_stored(world, monkeypatch):
    w = world
    setup(w)
    with_staff(w)
    monkeypatch.setenv("RESORT_WHATSAPP_ACCESS_TOKEN", "EAAB-test-token-123")

    def refuse(to, text):
        raise RuntimeError("Graph API rejected the request with token EAAB-test-token-123")

    monkeypatch.setattr(w.wa, "send_text", refuse)
    status = package_booking.alert(w.bot, prop(w), "Test alert", "PB-TEST-1")
    row = w.repo.list_package_alerts(w.p2.id)[0]
    assert status == "failed" and row["status"] == "failed" and row["booking_id"] == "PB-TEST-1"
    assert "RuntimeError" in row["detail"] and "EAAB-test-token-123" not in row["detail"]


# ----------------------------------------------------------------------------- 7-8: webhooks and superseded links

def test_7_duplicate_signed_webhooks_are_idempotent(world, monkeypatch):
    w = world
    monkeypatch.setenv("CASHFREE_SECRET_KEY", CASHFREE_SECRET)
    fake = with_real_railway_and_staff(w)
    pb, link = open_booking(w, fake)
    client = webhook_client(w)
    body = paid_event(pb["id"], link, TENT_ADVANCE)
    headers = signed_headers(body)
    real_handle = package_booking.handle_event
    monkeypatch.setattr(package_booking, "handle_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("restart")))
    # a crash while processing is answered with an error, so Cashfree sends the event again
    assert client.post(WEBHOOK, content=body, headers=headers).status_code == 500
    assert w.repo.get_package_booking(pb["id"])["status"] == "hold"
    monkeypatch.setattr(package_booking, "handle_event", real_handle)
    assert client.post(WEBHOOK, content=body, headers=headers).status_code == 200
    assert client.post(WEBHOOK, content=body, headers=headers).status_code == 200  # Cashfree retries it
    after = w.repo.get_package_booking(pb["id"])
    assert after["status"] == "paid" and after["paid_amount"] == TENT_ADVANCE
    assert sum("Booking Confirmed" in text for text in guest_texts(w)) == 1  # one confirmation (the glimpse), not two


def test_8_an_invalid_amount_or_a_superseded_link_cannot_confirm_a_booking(world):
    w = world
    fake = with_real_railway_and_staff(w)
    pb, old = open_booking(w, fake)
    now = w.clock.now()
    assert package_booking.handle_event(w.bot, PaymentEvent("paid", old, pb["id"], "pay_x", 1000), now) == "amount mismatch"
    assert w.repo.get_package_booking(pb["id"])["status"] == "hold"  # wrong amount: nothing confirmed
    expire(w, pb["id"])
    new = package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), now)["payment_link_id"]
    outcome = package_booking.handle_event(w.bot, PaymentEvent("paid", old, pb["id"], "pay_old", TENT_ADVANCE), now)
    assert outcome == "needs manual resolution"  # the old link is not the current one: the team decides
    after = w.repo.get_package_booking(pb["id"])
    assert after["status"] == "hold" and after["payment_link_id"] == new


# ----------------------------------------------------------------------------- 9-10: configuration

def test_9_a_missing_advance_setting_blocks_the_booking(world):
    w = world
    fake = with_real_railway_and_staff(w)
    doc = packages.doc_of(prop(w))
    for pk in doc["packages"]:  # the owner never saved the packages' advance (the property's own is not used)
        pk["advance_pct"] = None
    w.repo.save_property(replace(prop(w), packages=doc))
    enquire(w)
    confirm(w)
    assert w.repo.list_package_bookings(w.p2.id) == [] and fake.created == []  # no units held, no link
    assert any("advance percentage" in a["detail"] or "advance percentage" in a["text"]
               for a in w.repo.list_package_alerts(w.p2.id))


def test_10_bbq_stays_disabled_until_both_price_and_limit_are_saved(world):
    w = world
    setup(w, bbq=None)
    doc = packages.doc_of(prop(w))
    assert packages.bbq_offer(doc) is None
    with pytest.raises(packages.PackageError):
        packages.quote(doc, prop(w), packages.package_for(doc, 2), packages.stay_for(doc, "Tent"), 2, bbq_kg=2)
    for rate, limit in (("900", ""), ("", "10"), ("0", "10"), ("900", "0")):  # half a setting, or zero, is refused
        with pytest.raises(ValueError):
            packages.apply(doc, "bbq_save", {"rate_per_kg": rate, "max_kg": limit})
        assert packages.bbq_offer(doc) is None
    packages.apply(doc, "bbq_save", {"rate_per_kg": "900", "max_kg": "10"})
    assert packages.bbq_offer(doc) == (900, 10)
    packages.apply(doc, "bbq_save", {"rate_per_kg": "", "max_kg": ""})  # both empty = explicitly switched off
    assert packages.bbq_offer(doc) is None


# ----------------------------------------------------------------------------- 11: the mobile given at confirmation is the contact

def test_11_a_mobile_given_at_confirmation_replaces_the_saved_contact(world):
    """Live chat (2026-12-09): the guest typed a new mobile but the booking kept the WhatsApp number as its contact."""
    w = world
    with_real_railway_and_staff(w)
    enquire(w)
    confirm(w)  # the first yes: contact +919000000001
    first = w.repo.list_package_bookings(prop(w).id)[0]
    assert first["contact_mobile"] == "+919000000001"
    call(w, "confirm_package", {"guest_name": "Asha", "mobile": "+919000000002"})
    bookings = w.repo.list_package_bookings(prop(w).id)
    assert [b["contact_mobile"] for b in bookings] == ["+919000000002"]
    assert bookings[0]["phone"] == GUEST  # the chat's own number is still the booking's key


# ----------------------------------------------------------------------------- 12: a companion after a paid booking

def test_12_a_companion_after_a_paid_booking_gets_its_own_booking_and_the_paid_one_is_untouched(world):
    """Guest booked 2 adults (Tent) and paid; a friend is added. The friend gets a companion enquiry (1 adult) and their own
    booking and advance. The paid booking keeps its adults, units, link and status."""
    w = world
    with_real_railway_and_staff(w)
    enquire(w)  # 2 adults, Tent, the first summary
    confirm(w)
    pb = w.repo.list_package_bookings(prop(w).id)[0]
    paid = package_booking.handle_event(w.bot, PaymentEvent("paid", pb["payment_link_id"], pb["id"], "pay_1", TENT_ADVANCE),
                                        w.clock.now())
    assert paid == "paid"
    before = w.repo.get_package_booking(pb["id"])

    result, _ = call(w, "update_enquiry", {"companion": True, "adults": 1, "stay_type": "Tent"})
    assert result["facts"].get("paid_unit_room") == 1  # the paid Tent (2 of 3) still has room: join or separate is asked first
    call(w, "update_enquiry", {"companion": True, "adults": 1, "stay_type": "Tent", "companion_separate": True})
    cres, _ = call(w, "confirm_package", {"guest_name": "Ravi", "mobile": "+919000000003"})
    assert cres.get("ok"), cres

    bookings = {b["id"]: b for b in w.repo.list_package_bookings(prop(w).id)}
    assert len(bookings) == 2
    after = bookings[pb["id"]]
    assert after["status"] == "paid" and after["adults"] == 2 and after["units"] == before["units"]
    assert after["payment_link_id"] == before["payment_link_id"] and after["paid_amount"] == before["paid_amount"]
    companion = next(b for b in bookings.values() if b["id"] != pb["id"])
    assert companion["companion_of"].startswith(pb["id"] + "/") and companion["adults"] == 1  # paid id / companion's own id
    assert companion["advance"] == 1700  # 50 % of one Tent adult (3,400)
    assert companion["status"] == "hold" and companion["payment_link_id"]


# ----------------------------------------------------------------------------- 13: a cancelled companion ends its record

def test_13_cancelling_a_companion_booking_clears_its_companion_record(world):
    """The companion record must not outlive its booking: the guest's next message is the chat's own again."""
    w = world
    with_real_railway_and_staff(w)
    enquire(w)
    confirm(w)
    pb = w.repo.list_package_bookings(prop(w).id)[0]
    package_booking.handle_event(w.bot, PaymentEvent("paid", pb["payment_link_id"], pb["id"], "pay_1", TENT_ADVANCE), w.clock.now())
    call(w, "update_enquiry", {"companion": True, "adults": 1, "stay_type": "Tent", "companion_separate": True})
    cres, _ = call(w, "confirm_package", {"guest_name": "Ravi", "mobile": "+919000000003"})
    assert cres.get("ok"), cres
    companion = next(b for b in w.repo.list_package_bookings(prop(w).id) if b["id"] != pb["id"])
    assert "agent_companion" in w.repo.get_state(GUEST)

    package_booking.cancel(w.bot, companion["id"], w.clock.now())

    assert "agent_companion" not in w.repo.get_state(GUEST)
    assert w.repo.get_package_booking(pb["id"])["status"] == "paid"  # the paid booking is untouched


# ----------------------------------------------------------------------------- 14: an unchecked payment is not 'not received'

def test_14_a_failed_payment_check_is_reported_as_unchecked_not_as_not_received(world):
    from app.resort.payments import PaymentError
    w = world
    with_real_railway_and_staff(w)
    enquire(w)
    confirm(w)  # an open hold with its payment link

    def provider_down(link_id):
        raise PaymentError("Cashfree HTTP 404")
    w.bot.payments.link_status = provider_down
    result, _ = call(w, "check_payment", {})
    assert result["facts"].get("payment_check_failed") is True
    assert result["facts"].get("payment_received") is None


# ----------------------------------------------------------------------------- 15: the same dates, another party

def test_15_a_new_request_for_paid_dates_with_another_party_is_not_called_already_confirmed(world):
    """After a reset, a new request for the paid dates with a different number of people is not the paid booking."""
    w = world
    with_real_railway_and_staff(w)
    enquire(w)  # 2 adults
    confirm(w)
    pb = w.repo.list_package_bookings(prop(w).id)[0]
    package_booking.handle_event(w.bot, PaymentEvent("paid", pb["payment_link_id"], pb["id"], "pay_1", TENT_ADVANCE), w.clock.now())
    result, _ = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": CI.isoformat(), "check_out": CO.isoformat(),
                                           "adults": 5, "stay_type": "Tent"}, said="kanthalloor dec 13 to 15 , 5 ppl")
    # (2026-12-13: a paid package now ends the conversation, like a paid room booking, so the new request names the
    # place itself; a place from before the payment is never assumed)
    assert result["facts"].get("paid_party_differs") is True
    assert not result["facts"].get("already_paid")
    assert w.repo.get_package_booking(pb["id"])["adults"] == 2  # the paid booking is untouched


# ----------------------------------------------------------------------------- 16: owner's delete-all removes package bookings

def test_16_clear_package_bookings_removes_them_and_their_companion_records(world):
    w = world
    with_real_railway_and_staff(w)
    enquire(w)
    confirm(w)
    w.repo.set_state(GUEST, {**w.repo.get_state(GUEST), "agent_companion": {"package_booking_id": "PB-x", "adults": 1}})
    counts = w.repo.clear_package_bookings()
    assert counts["package_bookings"] == 1 and counts["companion_records"] == 1
    assert w.repo.list_package_bookings(prop(w).id) == []
    assert "agent_companion" not in w.repo.get_state(GUEST)

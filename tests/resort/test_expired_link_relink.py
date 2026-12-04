"""Expired payment link (2026-11-28): a guest who comes back after the hold ran out gets a NEW link for the SAME booking
and its outstanding advance, the old link is never sent again, no second booking is made, and a payment already made
on the old link is verified instead. Fake payments (MockPayments) and the real repository; no LLM."""

from __future__ import annotations

from test_agent_tools_2c import GUEST, all_booking_ids, book, run
from test_bot import world  # noqa: F401  (fixture)

from app.resort.db import SoldOut
from app.resort.payments import PaymentError


def expire(w, minutes: int = 20) -> None:
    """Time passes beyond the hold, and the sweep marks the unpaid hold expired (rooms released, link not paid)."""
    w.clock.advance(minutes=minutes)
    w.repo.expire_holds(w.clock.now())


def only_booking(w):
    rows = w.repo.list_bookings(phone=GUEST, limit=10)
    assert len(rows) == 1
    return rows[0]


def test_expired_unpaid_booking_gets_a_new_link_for_the_same_booking(world):
    w = world
    book(w)
    first = only_booking(w)
    expire(w)
    result, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    after = only_booking(w)
    assert result["ok"] and result["sent"] == ["pay"]
    assert after.id == first.id and after.status == "hold"
    assert after.advance == first.advance and after.total == first.total
    assert after.payment_link_id != first.payment_link_id
    assert w.pay.created[-1]["amount"] == first.advance and w.pay.created[-1]["booking_id"] == first.id
    assert after.payment_link_url in texts["pay"]
    assert all_booking_ids(w) == [first.id]


def test_return_hours_later_again_still_the_same_booking(world):
    w = world
    book(w)
    first = only_booking(w)
    expire(w)
    run(w, "send_payment_link", {"reason": "lost"}, live=True)
    expire(w, minutes=180)  # the guest comes back three hours later, after the new link ran out too
    result, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    assert result["ok"] and result["sent"] == ["pay"]
    assert all_booking_ids(w) == [first.id] and only_booking(w).status == "hold"
    # one link when the booking was made, one per return: three in all, every one for the same advance
    assert len(w.pay.created) == 3 and {c["amount"] for c in w.pay.created} == {first.advance}


def test_a_payment_made_on_the_old_link_is_verified_and_no_new_link_is_made(world):
    w = world
    book(w)
    first = only_booking(w)
    w.pay.paid_links[first.payment_link_id] = "pay_old_1"  # paid on the old link after it ran out
    expire(w)
    made_before = len(w.pay.created)
    result, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    assert result["facts"]["paid"] is True and "pay" not in result["sent"]
    assert len(w.pay.created) == made_before and only_booking(w).id == first.id


def test_a_provider_error_on_the_new_link_hands_off_and_changes_nothing(world, monkeypatch):
    w = world
    book(w)
    first = only_booking(w)
    expire(w)

    def down(*args, **kwargs):
        raise PaymentError("Razorpay HTTP 500")

    monkeypatch.setattr(w.pay, "create_payment_link", down)
    result, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    after = only_booking(w)
    assert result["ok"] is False and result["facts"]["numbers"] and "pay" not in result["sent"]
    assert after.status == "expired" and after.payment_link_id == first.payment_link_id


def test_rooms_gone_sends_no_link_and_closes_the_new_one(world, monkeypatch):
    w = world
    book(w)
    first = only_booking(w)
    expire(w)

    def taken(*args, **kwargs):
        raise SoldOut("the rooms went to someone else")

    monkeypatch.setattr(w.repo, "reinstate_hold", taken)
    result, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    assert result["ok"] is False and "pay" not in result["sent"]
    assert only_booking(w).status == "expired"
    assert w.pay.cancelled == [w.pay.created[-1]["id"]]


def test_the_old_link_is_never_sent_again(world):
    w = world
    book(w)
    first = only_booking(w)
    expire(w)
    _, texts, _ = run(w, "send_payment_link", {"reason": "lost"}, live=True)
    assert first.payment_link_url not in texts.get("pay", "")

"""Owner-configured terms: a booking keeps the cancellation tiers and check-in/out times it was made with, the refund
suggestion uses those tiers (and none when none are saved), the booking page shows its own advance, and the property
form clears the tiers when the owner blanks them. Five targeted tests. No WhatsApp or Razorpay call: database and pages only."""

from __future__ import annotations

from datetime import timedelta

from app.resort import refunds
from app.resort.dashboard.deps import BASE
from app.resort.models import Booking
from test_dashboard import PHONE, env, login, now_utc, today_ist  # noqa: F401  (fixture)

TIERS_A = [{"days_before": 7, "retention_pct": 10}, {"days_before": 0, "retention_pct": 100}]
TIERS_B = [{"days_before": 30, "retention_pct": 50}]


def _held(repo, prop, rt, *, days=10, advance_pct=None) -> Booking:
    """A hold on the property's room type, booked now with the property's current terms (the snapshot)."""
    now = now_utc()
    d = today_ist() + timedelta(days=days)
    b = Booking(prop.id, rt.id, PHONE, d, d + timedelta(days=2), 2, 0, 1, 8000, 4000, now, status="hold",
                guest_name="Asha", hold_expires_at=now + timedelta(minutes=15), advance_pct=advance_pct or 0)
    return repo.create_hold(b, now)


# ----------------------------------------------------------------------------- 1. the booking keeps the terms it was made with

def test_1_a_booking_keeps_the_check_in_time_and_tiers_it_was_made_with(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.cancel_policy, p1.checkin_time, p1.checkout_time = TIERS_A, "14:00", "11:00"
    repo.save_property(p1)
    old = _held(repo, p1, rt1)
    p1.cancel_policy, p1.checkin_time = TIERS_B, "16:30"  # the owner changes the terms afterwards
    repo.save_property(p1)
    kept = repo.get_booking(old.id)
    assert kept.terms == {"checkin_time": "14:00", "checkout_time": "11:00", "cancel_policy": TIERS_A}
    fresh = _held(repo, p1, rt1, days=20)  # a new booking uses the saved, latest terms
    assert repo.get_booking(fresh.id).terms["checkin_time"] == "16:30"
    assert repo.get_booking(fresh.id).terms["cancel_policy"] == TIERS_B


# ----------------------------------------------------------------------------- 2. the refund follows the booking's tiers

def test_2_the_refund_suggestion_uses_the_tiers_saved_with_the_booking_and_none_when_there_are_none(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.cancel_policy = TIERS_A
    repo.save_property(p1)
    b = _held(repo, p1, rt1, days=10)  # 10 days left: the 7-day row (keeps 10 %) applies
    b.status = "paid"
    repo.save_booking(b)
    p1.cancel_policy = []  # the owner removes every tier afterwards
    repo.save_property(p1)
    stored = repo.get_booking(b.id)
    # total 8000, paid 4000, keep 10 % of the total (800): refund 3200 = 80 % of what was paid
    assert refunds.suggested_refund(repo.get_property(p1.id), stored, today_ist(), []) == (80, 3200)
    # a booking made after the tiers were removed has no tiers: no suggestion, never a guessed 0 %
    later = repo.get_booking(_held(repo, p1, rt1, days=12).id)
    assert refunds.suggested_refund(repo.get_property(p1.id), later, today_ist(), []) == (None, None)


# ----------------------------------------------------------------------------- 3. the booking page shows the booking's own advance and times

def test_3_the_booking_page_shows_the_advance_and_check_in_time_recorded_with_the_booking(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.checkin_time, p1.checkout_time, p1.cancel_policy = "14:00", "11:00", TIERS_A
    repo.save_property(p1)
    b = _held(repo, p1, rt1, advance_pct=40)
    p1.checkin_time = "16:30"  # changed after the booking was made
    repo.save_property(p1)
    client, token = login(app)
    page = client.get(f"{BASE}/bookings/{b.id}").text
    assert "from 14:00" in page and "from 16:30" not in page
    assert "Advance due (40%)" in page  # the booking's own percentage, not the property's
    assert "No cancellation tiers were saved" not in page  # this booking has tiers, so no missing-tiers warning


# ----------------------------------------------------------------------------- 4. the property page warns when no tiers are saved

def test_4_the_property_page_warns_when_no_cancellation_tiers_are_saved(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    p2.cancel_policy = []  # the owner has not saved any tiers
    repo.save_property(p2)
    assert "No cancellation tiers are saved" in client.get(f"{BASE}/properties/{p2.id}").text
    p2.cancel_policy = TIERS_A
    repo.save_property(p2)
    assert "No cancellation tiers are saved" not in client.get(f"{BASE}/properties/{p2.id}").text


# ----------------------------------------------------------------------------- 5. blanking every tier in the form clears them

def test_5_blanking_every_cancellation_row_in_the_property_form_clears_the_saved_tiers(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.cancel_policy = TIERS_A
    repo.save_property(p1)
    client, token = login(app)
    form = {"csrf": token, "name": p1.name, "advance_pct": "50", "gst_pct": "0", "active": "on",
            "checkin_time": "14:00", "checkout_time": "11:00", "invoice_prefix": "TST", "adult_min_age": "6",
            "pricing_basis": "room"}
    form.update({f"cp_days_{i}": "" for i in range(1, 6)} | {f"cp_pct_{i}": "" for i in range(1, 6)})
    client.post(f"{BASE}/properties/{p1.id}", data=form)
    assert repo.get_property(p1.id).cancel_policy == []

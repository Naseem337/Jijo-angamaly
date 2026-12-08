"""Payment-link expiry, per-category advance, and lease heartbeat/ownership: ten focused tests.

Cashfree is the real CashfreePayments client against cashfree_fake.FakeCashfree (no network, no keys, no money).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from app.resort import availability as av
from app.resort import package_booking
from app.resort.availability import AdvanceNotConfigured
from app.resort.db import LeaseLost, ResortRepo
from app.resort.models import Booking
from owner_settings import RoomType
from cashfree_fake import FakeCashfree
from test_bot import GUEST, world  # noqa: F401  (fixture)
from test_kanthalloor_packages import CI, CO, book, prop, setup


def with_real_cashfree(w) -> FakeCashfree:
    setup(w)  # Kanthalloor: advance 50 % saved, package link time 9 minutes saved
    fake = FakeCashfree()
    w.bot.payments = fake.provider()
    return fake


def open_booking(w):
    pb = package_booking.start_payment(w.bot, prop(w), book(w, "Tent"), w.clock.now())
    return pb, pb["payment_link_id"]


def expire(w, pb_id: str) -> None:
    pb = w.repo.get_package_booking(pb_id)
    pb["status"] = "expired"
    w.repo.save_package_booking(pb)


# ----------------------------------------------------------------------------- 1. 9-minute expiry and the saved snapshot

def test_1_package_holds_and_links_end_after_the_saved_nine_minutes_and_a_later_change_does_not_move_them(world):
    w = world
    fake = with_real_cashfree(w)
    now = w.clock.now()
    pb, _ = open_booking(w)
    assert pb["link_minutes"] == 9
    assert datetime.fromisoformat(pb["hold_expires_at"]) == now + timedelta(minutes=9)  # the application's expiry
    # Cashfree's link ends HOLD_MINUTES (9) after the provider makes it (its own clock; the booking clock is fixed in tests)
    import time
    assert abs(fake.created[-1]["expire_by"] - (time.time() + 9 * 60)) < 120
    w.repo.save_property(replace(prop(w), package_link_minutes=5))  # the owner later changes the setting
    again = w.repo.get_package_booking(pb["id"])
    assert again["link_minutes"] == 9 and again["hold_expires_at"] == pb["hold_expires_at"]  # the booking keeps its own


# ----------------------------------------------------------------------------- 2-3. renewal after expiry

def test_2_an_expired_link_renews_the_same_booking_with_a_new_link_only_after_the_old_one_is_closed(world):
    w = world
    fake = with_real_cashfree(w)
    pb, old = open_booking(w)
    expire(w, pb["id"])
    renewed = package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), w.clock.now())
    assert renewed["id"] == pb["id"] and renewed["payment_link_id"] != old
    assert fake.cancelled == [old] and len(fake.created) == 2
    assert len(w.repo.list_package_bookings(w.p2.id)) == 1  # no duplicate booking


def test_3_an_uncertain_payment_status_or_link_closure_blocks_renewal_and_hands_off(world):
    w = world
    fake = with_real_railway_fake(w)
    pb, old = open_booking(w)
    expire(w, pb["id"])
    fake.fail_status = True  # Razorpay cannot say whether it was paid: never assume unpaid
    with pytest.raises(package_booking.RenewalBlocked):
        package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), w.clock.now())
    fake.fail_status = False
    fake.fail_close = True  # the status is known, but Razorpay does not confirm the old link closed
    with pytest.raises(package_booking.RenewalBlocked):
        package_booking.renew(w.bot, prop(w), w.repo.get_package_booking(pb["id"]), w.clock.now())
    after = w.repo.get_package_booking(pb["id"])
    assert after["payment_link_id"] == old and fake.cancelled == [] and len(fake.created) == 1  # nothing changed
    assert w.repo.get_package_booking(pb["id"])["status"] == "expired"


def with_real_railway_fake(w) -> FakeCashfree:
    return with_real_cashfree(w)


# ----------------------------------------------------------------------------- 4-7. one advance % per property

def _room(w, name: str, base_rate: int) -> RoomType:
    return w.repo.save_room_type(RoomType(w.p1.id, name, units=3, base_rate=base_rate))


def _set_advance(w, pct: int | None) -> None:
    w.repo.save_property(replace(w.repo.get_property(w.p1.id), advance_pct=pct))


def test_4_every_room_category_uses_the_propertys_one_advance_percentage(world):
    w = world
    _set_advance(w, 40)
    prop_p1 = w.repo.get_property(w.p1.id)
    a, b = _room(w, "Alpha", 1000), _room(w, "Bravo", 1000)
    qa = av.quote(prop_p1, a, [], CI, CO, 1)
    qb = av.quote(prop_p1, b, [], CI, CO, 1)
    assert (qa.total, qa.advance, qa.advance_pct) == (2000, 800, 40)
    assert (qb.total, qb.advance, qb.advance_pct) == (2000, 800, 40)


def test_5_a_stay_split_over_categories_uses_the_same_percentage_for_each_part(world):
    w = world
    _set_advance(w, 40)
    prop_p1 = w.repo.get_property(w.p1.id)
    a, b = _room(w, "Alpha", 1000), _room(w, "Bravo", 2000)
    qa, qb = av.quote(prop_p1, a, [], CI, CO, 1), av.quote(prop_p1, b, [], CI, CO, 1)
    total, advance = qa.total + qb.total, qa.advance + qb.advance
    assert total == 6000 and advance == 800 + 1600  # 40 % of 2,000 plus 40 % of 4,000
    assert advance == round(qa.total * 40 / 100) + round(qb.total * 40 / 100)


def test_6_a_property_without_an_advance_percentage_blocks_the_payment_link(world):
    w = world
    _set_advance(w, None)  # the owner never saved the property's advance %
    prop_p1 = w.repo.get_property(w.p1.id)
    room = _room(w, "Charlie", 1000)
    with pytest.raises(AdvanceNotConfigured, match="Advance to pay online"):
        av.quote(prop_p1, room, [], CI, CO, 1)  # no price with an advance is ever produced
    for bad in (0, 101):
        _set_advance(w, bad)
        with pytest.raises(AdvanceNotConfigured):
            av.advance_for(w.repo.get_property(w.p1.id), 2000)  # 0 and over 100 are not percentages


def test_7_existing_bookings_keep_their_advance_after_a_settings_change(world):
    w = world
    _set_advance(w, 40)
    rt = _room(w, "Echo", 1000)
    now = w.clock.now()
    held = w.repo.create_holds([Booking(w.p1.id, rt.id, GUEST, CI, CO, 2, 0, 1, 2000, 800, now, status="hold",
                                        hold_expires_at=now + timedelta(minutes=9), advance_pct=40)], now)[0]
    _set_advance(w, 10)  # the owner changes the property's advance % afterwards
    stored = w.repo.get_booking(held.id)
    assert (stored.advance, stored.advance_pct, stored.total) == (800, 40, 2000)  # the booking keeps its snapshot


# ----------------------------------------------------------------------------- 8-10. lease heartbeat and ownership

def _lease_expiry(repo: ResortRepo, key: str) -> str:
    return repo._one("SELECT expires_at FROM package_leases WHERE key=?", (key,))["expires_at"]


def test_8_a_heartbeat_extends_a_valid_lease(world):
    repo = world.repo
    with repo.lease("pb:HEARTBEAT", ttl_s=2, heartbeat_s=0.05) as held:
        first = _lease_expiry(repo, "pb:HEARTBEAT")
        import time
        time.sleep(0.3)
        assert _lease_expiry(repo, "pb:HEARTBEAT") > first  # the background heartbeat moved it forward
        held.check()  # still ours


def test_9_a_stale_owner_cannot_modify_or_release_a_newer_lease(world):
    repo_a = world.repo
    repo_b = ResortRepo(repo_a._db.execute("PRAGMA database_list").fetchone()["file"])  # the newer owner's connection
    with repo_a.lease("pb:STALE", ttl_s=60, heartbeat_s=60) as stale:
        repo_a._run("UPDATE package_leases SET expires_at=? WHERE key='pb:STALE'",
                    ("2000-01-01T00:00:00+00:00",))  # the stale owner's lease has run out
        with repo_b.lease("pb:STALE", wait_s=0) as newer:
            assert stale.beat() is False and stale.lost  # it cannot extend the newer owner's lease
            with pytest.raises(LeaseLost):
                stale.check()  # nor prove ownership, so it changes nothing
            stale.release()  # its release only removes its own token: the newer lease stays
            row = repo_a._one("SELECT token FROM package_leases WHERE key='pb:STALE'")
            assert row is not None and row["token"] == newer.token
    assert repo_a._one("SELECT token FROM package_leases WHERE key='pb:STALE'") is None  # the newer owner released it


def test_10_a_lost_heartbeat_stops_every_unsafe_mutation(world):
    w = world
    fake = with_real_cashfree(w)
    pb = book(w, "Tent")  # made before the lease exists: a stored, unpaid hold with no link yet
    with w.repo.lease(f"pb:{pb['id']}", ttl_s=60, heartbeat_s=0.05) as held:
        w.repo._run("UPDATE package_leases SET token='someone-else' WHERE key=?", (f"pb:{pb['id']}",))  # another owner took it
        import time
        time.sleep(0.3)  # the heartbeat finds the row is no longer its own
        assert held.lost
        with pytest.raises(LeaseLost):
            package_booking.start_payment(w.bot, prop(w), pb, w.clock.now())  # would create a link: refused
    assert fake.created == []  # no payment link was made
    assert w.repo.get_package_booking(pb["id"])["payment_link_id"] == ""  # and nothing was saved as paid or linked

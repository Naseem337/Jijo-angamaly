"""The owner's settings are the only source of capacity, GST, invoice prefix and the adult age: a missing one is refused (never
guessed), the saved maximum adults controls how many fit, existing data keeps the owner's rule once (migration), and the
dashboard refuses a blank adult age. Five targeted tests. Uses app.resort.models directly, so nothing is filled in for them."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from urllib.parse import unquote

import pytest

from app.core.clock import IST
from app.resort import availability as av
from app.resort import billing
from app.resort.db import ResortRepo
from app.resort.dashboard.deps import BASE
from app.resort.models import Booking, Property, RoomType
from test_dashboard import env, login  # noqa: F401  (fixture)


# ----------------------------------------------------------------------------- 1. saved maximum adults controls the room

def test_1_the_saved_maximum_adults_and_default_per_room_control_capacity_not_a_fixed_number():
    big = RoomType("P", "Family", units=3, max_adults=4, adults_per_room_default=2, max_children=2, max_occupancy=6, base_rate=4000, priority=1)
    small = RoomType("P", "Couple", units=3, max_adults=3, adults_per_room_default=2, max_children=0, max_occupancy=2, base_rate=4000, priority=2)
    assert (av.room_cap(big), av.base_per_room(big)) == (4, 2)  # 4 adults at most, 2 by default (no fixed 3)
    assert av.room_cap(small) == 2  # guests-per-room (2) is the lower limit
    assert av.plan_rooms(big, 8, 0, free=4) == (4, 0)  # 8 adults at the default of 2 per room
    assert av.plan_rooms(big, 8, 0, free=4, wanted=2) == (2, 0)  # the guest asks for 2 rooms: up to 4 adults each
    assert av.largest_room_cap([big, small]) == 4


# ----------------------------------------------------------------------------- 2. an unset capacity is not offered

def test_2_a_room_type_with_capacity_not_saved_holds_nobody_and_lists_what_is_missing():
    unset = RoomType("P", "Deluxe", units=2, base_rate=4000, advance_pct=50)  # no capacity saved
    assert not av.usable_capacity(unset)
    assert av.room_cap(unset) == 0 and av.base_per_room(unset) == 0
    assert av.min_rooms(unset, 2, 0) is None and av.plan_rooms(unset, 2, 0, free=2) is None
    assert av.mixed_rooms([(unset, 2)], 2, 0) is None
    assert av.capacity_gaps(unset) == ["Max adults per room", "Adults per room (default)",
                                       "Max guests per room (total)", "Max children per room", "Priority"]


# ----------------------------------------------------------------------------- 3. GST and the invoice prefix are refused when unset

def test_3_a_price_without_a_saved_gst_or_an_invoice_without_a_saved_prefix_is_refused():
    prop = Property("Resort", gst_pct=None, invoice_prefix="", pricing_basis="room", advance_pct=50)
    rt = RoomType(prop.id, "Deluxe", units=1, base_rate=4000, advance_pct=50, max_adults=2, max_children=1,
                  max_occupancy=3, adults_per_room_default=2)
    d = date(2026, 12, 10)
    with pytest.raises(av.SettingNotConfigured, match="GST"):
        av.quote(prop, rt, [], d, date(2026, 12, 12), 1)
    booking = Booking(prop.id, rt.id, "+919847012345", d, date(2026, 12, 12), 2, 0, 1, 8000, 4000,
                      datetime(2026, 12, 1, tzinfo=timezone.utc))
    with pytest.raises(ValueError, match="invoice prefix"):
        billing.invoice_number(booking, prop)
    prop.gst_pct, prop.invoice_prefix = 0, "RES"  # saved (0 = rates include GST): the same operations now work
    assert av.quote(prop, rt, [], d, date(2026, 12, 12), 1).total == 8000
    assert billing.invoice_number(booking, prop).startswith("RES-2026-")


# ----------------------------------------------------------------------------- 4. existing data keeps the owner's rule, once

def test_4_existing_rows_without_the_new_settings_get_the_owners_rule_once_and_saved_blanks_are_kept(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    repo = ResortRepo(path)
    legacy = repo.save_property(Property("Old resort"))
    room = repo.save_room_type(RoomType(legacy.id, "Old room", units=1, base_rate=3000, advance_pct=50,
                                        max_adults=2, max_children=1, max_occupancy=3))
    kept = repo.save_property(Property("Blank age saved"))  # the owner saved the age as blank: must stay blank
    # simulate rows written before these settings existed
    with repo._lock:
        for table, row_id, key in (("properties", legacy.id, "adult_min_age"),
                                   ("room_types", room.id, "adults_per_room_default")):
            data = json.loads(repo._db.execute(f"SELECT data FROM {table} WHERE id=?", (row_id,)).fetchone()["data"])
            data.pop(key)
            repo._db.execute(f"UPDATE {table} SET data=? WHERE id=?", (json.dumps(data), row_id))
    reopened = ResortRepo(path)  # the migration runs on open
    assert reopened.get_property(legacy.id).adult_min_age == 6
    assert reopened.get_room_type(room.id).adults_per_room_default == 2  # min(2, max guests 3)
    assert reopened.get_property(kept.id).adult_min_age is None  # never changed once the owner has saved the setting
    again = ResortRepo(path)  # a second start changes nothing
    assert again.get_property(legacy.id).adult_min_age == 6


# ----------------------------------------------------------------------------- 5. the dashboard refuses a blank adult age

def test_5_the_property_form_refuses_a_blank_adult_age_and_keeps_the_saved_one(env):
    repo, app, (p1, _, _, _) = env
    client, token = login(app)
    assert repo.get_property(p1.id).adult_min_age == 6
    resp = client.post(f"{BASE}/properties/{p1.id}", data={
        "csrf": token, "name": p1.name, "advance_pct": "50", "gst_pct": "0", "active": "on", "invoice_prefix": "PZR",
        "checkin_time": "14:00", "checkout_time": "11:00", "adult_min_age": ""})
    assert "Adults are persons above (years)" in unquote(str(resp.url))  # the owner is told which setting is missing
    assert repo.get_property(p1.id).adult_min_age == 6  # nothing silently changed

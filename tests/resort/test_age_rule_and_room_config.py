"""The adult age rule and the room settings come from the owner's saved configuration: the booking form the guest is sent
carries the property's own age; a missing age refuses the form; the extra-bed question uses only the room categories
offered to this guest; a room whose units, rate or priority is not saved is neither offered nor priced. Five targeted
tests, using the bot fixture from test_bot (no WhatsApp or Razorpay call)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.resort import availability as av
from app.resort.agent import photos_plan as pp
from app.resort.i18n import t
from app.resort.models import Property, RoomType
from test_bot import world  # noqa: F401  (fixture)


def _with(w, prop, **changes):
    current = w.repo.get_property(prop.id)
    return w.repo.save_property(Property(**{**current.__dict__, **changes}))


# ----------------------------------------------------------------------------- 1. the guest's form carries the property's age

def test_1_the_booking_form_the_guest_is_sent_carries_that_propertys_saved_age(world):
    w = world
    _with(w, w.p1, adult_min_age=10)
    text = w.bot.form_text({"bk": {"property_id": w.p1.id}}, "en")
    assert "Number of adults (above 10 years) :" in text
    assert "above 6" not in text
    kanthalloor = w.bot.form_text({"bk": {"property_id": w.p2.id}}, "en")  # the other property keeps its own age
    assert "Number of adults (above 6 years) :" in kanthalloor


# ----------------------------------------------------------------------------- 2. no saved age: the form is refused

def test_2_without_a_saved_age_the_form_and_its_lines_are_refused_with_a_clear_message(world):
    w = world
    _with(w, w.p1, adult_min_age=None)
    with pytest.raises(av.SettingNotConfigured, match="adult age limit"):
        w.bot.form_text({"bk": {"property_id": w.p1.id}}, "en")
    with pytest.raises(av.SettingNotConfigured, match="no property"):
        w.bot.form_text({}, "en")  # no property chosen yet
    assert pp.form_lines({}, 10) == ["Check in :", "Check out :", "Number of adults (above 10 years) :", "Number of rooms:"]
    with pytest.raises(ValueError, match="adult age"):
        pp.form_lines({}, None)


def test_per_person_resort_form_has_no_rooms_line():
    # Kanthalloor (per-person packages): the form asks only dates and adults, never the number of rooms
    assert pp.form_lines({}, 6, per_person=True) == ["Check in :", "Check out :", "Number of adults (above 6 years) :"]
    assert pp.form_lines({"check_in": True}, 6, per_person=True) == ["Check out :", "Number of adults (above 6 years) :"]


# ----------------------------------------------------------------------------- 3. the extra-bed question uses the offered category

def test_3_the_extra_bed_question_follows_the_offered_room_category_only(world):
    w = world
    prop = _with(w, w.p1, extra_bed_rate=500)
    small = RoomType(prop.id, "Small", units=1, max_adults=2, adults_per_room_default=2, max_children=0, max_occupancy=2,
                     base_rate=3000, advance_pct=50, priority=5)
    big = RoomType(prop.id, "Big", units=1, max_adults=4, adults_per_room_default=3, max_children=0, max_occupancy=4,
                   base_rate=5000, advance_pct=50, priority=6)
    ask = t("ask_extra_bed", "en")
    contact = t("ask_contact", "en")
    # 3 adults in one room: above the small room's default of 2, but within the big room's default of 3
    assert w.bot._contact_or_bed({"bk": {"property_id": prop.id}}, prop, "en", 3, 1, [small]) == ask
    assert w.bot._contact_or_bed({"bk": {"property_id": prop.id}}, prop, "en", 3, 1, [big]) == contact
    # a category whose capacity is not saved blocks the question with a configuration error
    unset = RoomType(prop.id, "Unset", units=1, base_rate=3000, advance_pct=50, priority=7)
    with pytest.raises(av.SettingNotConfigured, match="Unset"):
        w.bot._contact_or_bed({"bk": {"property_id": prop.id}}, prop, "en", 3, 1, [unset])


# ----------------------------------------------------------------------------- 4. units, rate or priority not saved: not offered, not priced

def test_4_a_room_type_without_saved_units_rate_or_priority_is_not_offered_and_not_priced(world):
    w = world
    prop = w.repo.get_property(w.p1.id)
    rt = RoomType(prop.id, "Unset", max_adults=2, adults_per_room_default=2, max_children=0, max_occupancy=2,
                  advance_pct=50)  # no units, base rate or priority
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert av.free_units(rt, [], date(2026, 12, 1), date(2026, 12, 3), now) == 0
    assert {"Number of rooms", "Base rate", "Priority"} <= set(av.capacity_gaps(rt))
    assert not av.usable_capacity(rt)
    with pytest.raises(av.SettingNotConfigured, match="base rate"):
        av.quote(prop, rt, [], date(2026, 12, 1), date(2026, 12, 3), 1)


# ----------------------------------------------------------------------------- 5. rooms without a saved priority are listed last

def test_5_a_room_type_without_a_saved_priority_is_listed_after_the_prioritised_ones(world):
    w = world
    unset = w.repo.save_room_type(RoomType(w.p1.id, "No priority", units=1, base_rate=2000, max_adults=2,
                                           adults_per_room_default=2, max_children=0, max_occupancy=2, advance_pct=50))
    names = [r.name for r in w.repo.list_room_types(w.p1.id)]
    assert names[-1] == unset.name
    assert w.repo.get_room_type(unset.id).priority is None  # nothing was filled in silently

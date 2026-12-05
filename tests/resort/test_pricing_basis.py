"""The owner's charge option (dashboard > property > 'Charge the room rate'): per room per night, or per adult per night.
The nightly rate is multiplied by rooms (per room) or by adults (per adult). An option that is not saved refuses the
price, and a mixed booking splits the adults over its categories the same way the booked adults are split.
Four focused tests; the values are plain test numbers, no network, no payment call."""

from __future__ import annotations

from datetime import date

import pytest

from app.resort import availability as av
from app.resort import models
from owner_settings import Property, RoomType

CI, CO = date(2026, 12, 10), date(2026, 12, 12)  # 2 nights


def test_1_per_room_charges_the_rate_for_every_room_whatever_the_adults():
    prop = Property("Resort", gst_pct=0, pricing_basis="room")
    rt = RoomType(prop.id, "Deluxe", units=3, base_rate=4000, advance_pct=50, max_adults=3, max_occupancy=3,
                  adults_per_room_default=2)
    q = av.quote(prop, rt, [], CI, CO, 2, adults=4)  # 2 rooms, 4 adults: 2 rooms x 4000 x 2 nights
    assert q.subtotal == 16000 and q.total == 16000


def test_2_per_person_charges_the_rate_for_every_adult_and_rooms_do_not_multiply_the_rent():
    prop = Property("Resort", gst_pct=0, pricing_basis="person")
    rt = RoomType(prop.id, "Deluxe", units=3, base_rate=4000, advance_pct=50, max_adults=3, max_occupancy=3,
                  adults_per_room_default=2)
    q = av.quote(prop, rt, [], CI, CO, 2, adults=3)  # 3 adults x 4000 x 2 nights (the rooms are not charged again)
    assert q.subtotal == 24000 and q.total == 24000


def test_3_an_unsaved_option_or_missing_adults_refuses_the_price():
    rt = RoomType("P-1", "Deluxe", units=3, base_rate=4000, advance_pct=50, max_adults=3, max_occupancy=3,
                  adults_per_room_default=2)
    unset = models.Property("Resort", gst_pct=0)  # pricing_basis never saved
    with pytest.raises(av.SettingNotConfigured, match="per room or per person"):
        av.quote(unset, rt, [], CI, CO, 1, adults=2)
    per_person = Property("Resort", gst_pct=0, pricing_basis="person")
    with pytest.raises(av.SettingNotConfigured, match="adults"):
        av.quote(per_person, rt, [], CI, CO, 1)  # no adults given: nothing is priced per adult by guess


def test_4_a_mixed_stay_splits_the_adults_over_its_categories_each_default_first_and_never_over_capacity():
    deluxe = RoomType("P-1", "Deluxe", units=2, base_rate=4000, advance_pct=50, max_adults=3, max_occupancy=3,
                      adults_per_room_default=2)
    family = RoomType("P-1", "Family Suite", units=2, base_rate=8000, advance_pct=50, max_adults=4, max_occupancy=4,
                      adults_per_room_default=2)
    split = av.split_adults([(deluxe, 1), (family, 1)], 5)
    assert sum(split) == 5 and split[0] <= 3 and split[1] <= 4  # never over either category's saved maximum
    assert split == [3, 2]  # each room gets its default (2 + 2), the one extra adult goes into the first room
    with pytest.raises(ValueError):
        av.split_adults([(deluxe, 1), (family, 1)], 8)  # 3 + 4 is the most: 8 would be over the saved capacity

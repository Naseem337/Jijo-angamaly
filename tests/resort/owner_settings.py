"""Test data for the owner's settings.

Production code has NO defaults for owner settings: a Property or RoomType whose setting is unset is refused or not offered.
Tests that do not mention a setting use the two classes below, which fill ONLY the unset settings with explicit TEST values
(the values the code assumed before they were saved in the dashboard). Tests that check a missing setting build the object
with app.resort.models.Property / RoomType and leave it unset.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.resort import models

TEST_TIERS = [{"days_before": 7, "retention_pct": 10}, {"days_before": 3, "retention_pct": 25},
              {"days_before": 2, "retention_pct": 50}, {"days_before": 0, "retention_pct": 100}]


@dataclass
class Property(models.Property):
    def __post_init__(self) -> None:
        if not self.checkin_time:
            self.checkin_time = "14:00"
        if not self.checkout_time:
            self.checkout_time = "11:00"
        if self.advance_pct is None:
            self.advance_pct = 50
        if self.gst_pct is None:
            self.gst_pct = 0
        if not self.invoice_prefix:
            self.invoice_prefix = "TST"
        if self.adult_min_age is None:
            self.adult_min_age = 6
        if not self.cancel_policy:
            self.cancel_policy = [dict(row) for row in TEST_TIERS]
        if self.pricing_basis is None:
            self.pricing_basis = "room"  # test value: per room, as before the option


@dataclass
class RoomType(models.RoomType):
    def __post_init__(self) -> None:
        if self.max_adults is None:
            self.max_adults = 2
        if self.max_children is None:
            self.max_children = 1
        if self.max_occupancy is None:
            self.max_occupancy = 3
        if self.adults_per_room_default is None:
            self.adults_per_room_default = min(2, self.max_adults)
        if self.units is None:
            self.units = 1
        if self.base_rate is None:
            self.base_rate = 1000  # test value: a valid rate
        if self.priority is None:
            self.priority = 1
        if self.advance_pct is None:
            self.advance_pct = 50

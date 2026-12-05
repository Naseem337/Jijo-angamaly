"""Room capacity is the owner's saved setting per room category. The extra-bed question uses the SELECTED category's own
'Adults per room (default)', never the lowest default across all categories, and an unsaved category is never guessed.
Three focused tests, using the bot fixture from test_bot (no WhatsApp or Razorpay call)."""

from __future__ import annotations

import pytest

from app.resort import availability as av
from app.resort.agent.outbox import Outbox
from app.resort.agent.tools import AgentTools
from app.resort import models
from app.resort.models import Property
from owner_settings import RoomType
from test_bot import GUEST, world  # noqa: F401  (fixture)


def agent(w, args, call="update_enquiry"):
    box = Outbox(GUEST, dry_run=True)
    result = AgentTools(w.bot, GUEST, box).call(call, args)
    return result, {i.key: i.text for i in box.queue}


# ----------------------------------------------------------------------------- 1. each category's own default (pure)

def test_1_the_extra_bed_count_uses_each_selected_categorys_own_default(world):
    w = world
    deluxe = RoomType(**{**w.repo.get_room_type(w.deluxe.id).__dict__, "max_adults": 3})  # saved: max 3, default 2
    family = w.repo.get_room_type(w.family.id)  # saved: max 4 adults, default 2
    big_default = RoomType(**{**family.__dict__, "adults_per_room_default": 3})  # the owner saved 3 for this category
    # 3 adults in one Family Suite: 3 is its own default, so no room needs an extra bed (a lowest default of 2 would ask)
    assert av.rooms_needing_extra_bed([(big_default, 1)], 3) == 0
    # the same 3 adults in one Deluxe (default 2): one room above its default
    assert av.rooms_needing_extra_bed([(deluxe, 1)], 3) == 1
    # 4 adults in one Family Suite (default 3): one room above it
    assert av.rooms_needing_extra_bed([(big_default, 1)], 4) == 1


# ----------------------------------------------------------------------------- 2. an unsaved category is refused, never guessed

def test_2_a_category_without_its_saved_capacity_is_refused_by_the_helper(world):
    w = world
    unset = models.RoomType(w.p1.id, "Unset", units=1, base_rate=3000, priority=4, advance_pct=50)  # no capacity saved
    with pytest.raises(av.SettingNotConfigured, match="Unset"):
        av.rooms_needing_extra_bed([(unset, 1)], 2)


# ----------------------------------------------------------------------------- 3. the agent uses the selected category's default

def test_3_the_agent_does_not_ask_for_an_extra_bed_when_the_selected_category_holds_its_own_default(world):
    w = world
    prop = w.repo.get_property(w.p1.id)
    prop = w.repo.save_property(Property(**{**prop.__dict__, "extra_bed_rate": 500}))
    deluxe = w.repo.get_room_type(w.deluxe.id)
    family = w.repo.get_room_type(w.family.id)
    # the Family Suite is offered first and saves 3 adults as its own default; Deluxe (default 2) is the lower-priority room
    w.repo.save_room_type(RoomType(**{**deluxe.__dict__, "priority": 5}))
    w.repo.save_room_type(RoomType(**{**family.__dict__, "priority": 1, "adults_per_room_default": 3}))
    stay = {"place": "Alleppey", "check_in": "2026-11-10", "check_out": "2026-11-12", "adults": 3, "rooms": 1}
    result, texts = agent(w, stay)
    assert result["facts"]["rooms_offered"] == "1 Family Suite"
    assert not result["facts"]["extra_bed_question"] and "ask_extra_bed" not in texts
    assert result["facts"]["price"]["total"] == 2 * 8000  # the Family Suite's own rate for 2 nights, no extra bed added

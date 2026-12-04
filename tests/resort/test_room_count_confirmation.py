"""Room count needs the guest's own answer (owner, 2026-11-28). The number of guests never decides the rooms: with no room
count the bot asks 'How many rooms would you need?', checks and allocates nothing, and books nothing. A count the guest
gave (a number, or the rooms they picked) is used as before, and is not asked again. Guest count and room count are
two different things. No LLM: the tool handlers are called directly."""

from __future__ import annotations

from test_owner_rule_rooms import GUEST, agent, update  # noqa: F401  (agent / update are helpers)
from test_bot import world  # noqa: F401  (fixture)

from app.resort.agent.prompt import build_system_prompt
from app.resort.agent.state import Enquiry


def test_guest_count_alone_books_nothing(world):
    w = world
    result, texts = update(w, adults=5)
    assert result["facts"]["rooms_question"] is True and texts["ask_rooms"] == "How many rooms would you need?"
    booked, _ = agent(w, {"guest_name": "Asha", "mobile": "same"}, call="create_booking")
    assert booked["ok"] is False and w.repo.list_bookings(phone=GUEST) == []


def test_a_room_count_the_guest_gives_is_used_and_checked(world):
    result, texts = update(world, adults=3, rooms=2)
    assert "ask_rooms" not in texts and result["facts"].get("rooms_question") is not True
    assert result["next_step"] != "ask_rooms"


def test_rooms_picked_by_the_guest_count_as_the_answer(world):
    result, texts = update(world, adults=2, room_picks=[{"room_type": "Deluxe", "count": 1}])
    assert "ask_rooms" not in texts and result["next_step"] != "ask_rooms"


def test_a_count_given_earlier_is_not_asked_again(world):
    w = world
    update(w, adults=3, rooms=2)  # the guest said 2 rooms
    result, texts = update(w, adults=3)  # later turn: the AI passes no rooms; the saved count stands
    assert "ask_rooms" not in texts and result["facts"].get("rooms_question") is not True


def test_the_question_is_sent_in_the_guests_language(world):
    result, texts = update(world, adults=3, language="manglish")
    assert texts["ask_rooms"] == "Ethra rooms venam?"


def test_the_prompt_gives_the_ai_the_rule(world):
    prompt = build_system_prompt(world.bot, GUEST, Enquiry())
    assert "the number of guests never decides the rooms" in prompt
    assert "How many rooms would you need?" in prompt

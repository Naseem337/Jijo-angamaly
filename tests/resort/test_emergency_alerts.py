"""Emergency handling (2026-11-28): an emergency report makes the team alert URGENT at once, the alert is only reported as
sent when the send really worked, asks to warn other residents are never claimed, and the emergency stays active in
the conversation until the guest says it is over. The AI is a scripted fake here: these tests check the code path around
it. Whether the AI spots an emergency in Malayalam, Manglish or Hindi is checked live, not in this suite."""

from __future__ import annotations

from test_agent_turn import go
from test_bot import GUEST, STAFF, answer, tool, world  # noqa: F401  (world is a fixture)

from app.providers.llm.base import CACHE_SPLIT
from app.resort import chat
from app.resort.agent import conversation
from app.resort.agent.state import Enquiry
from app.resort.agent.turn import step_line


def alerts(w) -> list[str]:
    return [text for to, _kind, text in w.wa.sent if to == STAFF and "URGENT EMERGENCY" in text]


def tool_result(res, name: str) -> dict:
    return next(c["result"] for c in res.calls if c["name"] == name)


def dynamic(w) -> str:
    return w.llm.calls[-1].system.split(CACHE_SPLIT)[-1]


def test_fire_report_in_manglish_alerts_the_team_and_gives_the_safety_line(world):
    w = world
    res, box = go(w, "resort-il theeyanu, pukayundu, njan purathu pokan pattunnilla",
                  tool("talk_to_owner", reason="emergency", staff_note="fire and smoke in the resort, guest cannot leave"),
                  answer("Pettennu purathu safe aaya sthalathu pokuka. Ippol thanne 112 allenkil 101 vilikkuka."),
                  live=True)
    assert len(alerts(w)) == 1
    assert "Reported: fire and smoke in the resort" in alerts(w)[0]
    assert "112" in box.sent[-1].text and "name and mobile" not in box.sent[-1].text


def test_flood_or_drowning_alert_carries_the_guests_own_message_and_phone(world):
    w = world
    go(w, "vellam uyarunnu, njan neenthan kazhiyilla, help",
       tool("talk_to_owner", reason="emergency", staff_note="flood water rising, guest cannot swim"),
       answer("Ettavum uyaramulla sthalathu kayariyirikkuka. 112 vilikkuka."), live=True)
    text = alerts(w)[0]
    assert "vellam uyarunnu, njan neenthan kazhiyilla, help" in text
    assert chat.display_phone(GUEST) in text and "flood water rising, guest cannot swim" in text


def test_injury_and_inability_to_move_are_in_the_urgent_alert(world):
    w = world
    go(w, "I am burning and I cannot move",
       tool("talk_to_owner", reason="emergency", staff_note="burns, cannot move, injured"),
       answer("Please stay still if you can, and call 112 now."), live=True)
    assert "Reported: burns, cannot move, injured" in alerts(w)[0]


def test_the_team_alert_is_delivered_and_the_result_says_so(world):
    w = world
    res, _ = go(w, "fire in the room", tool("talk_to_owner", reason="emergency", staff_note="fire"),
                answer("Please call 112 now."), live=True)
    result = tool_result(res, "talk_to_owner")
    assert result["facts"]["alert_delivered"] == len(w.bot.staff_numbers(w.p1.id)) == 1
    assert result["facts"]["alert_failed"] == 0
    assert "reached the team" in result["note"]


def test_a_failed_team_alert_is_never_reported_as_sent(world, monkeypatch):
    w = world
    original = w.wa.send_text

    def staff_unreachable(to, text):
        if to == STAFF:
            raise RuntimeError("outside the 24 h window")
        return original(to, text)

    monkeypatch.setattr(w.wa, "send_text", staff_unreachable)
    res, box = go(w, "smoke in the corridor", tool("talk_to_owner", reason="emergency", staff_note="smoke"),
                  answer("Please call 112 now and contact the team."), live=True)
    result = tool_result(res, "talk_to_owner")
    assert result["facts"]["alert_delivered"] == 0 and result["facts"]["alert_failed"] == 1
    assert "NOT delivered" in result["note"] and "never say the team was alerted" in result["note"]
    assert alerts(w) == []


def test_asked_to_warn_other_residents_nothing_is_claimed_as_done(world):
    w = world
    _, box = go(w, "please warn everyone, people are sleeping and do not know",
                tool("talk_to_owner", reason="emergency", staff_note="asks to warn other residents, people sleeping"),
                answer("I cannot warn other guests. Please call 112 now and contact our team directly."), live=True)
    assert "asks to warn other residents" in alerts(w)[0]
    guest_text = box.sent[-1].text
    assert "112" in guest_text and "alerted" not in guest_text.lower() and "warned" not in guest_text.lower()


def test_booking_questions_do_not_interrupt_an_active_emergency(world):
    w = world
    go(w, "fire in the room", tool("talk_to_owner", reason="emergency", staff_note="fire"),
       answer("Please call 112 now."), live=True)
    go(w, "what is the price for two nights?", answer("Please call 112 first; we can talk about the stay after."),
       live=True)
    assert "EMERGENCY ACTIVE" in dynamic(w)


def test_a_normal_booking_conversation_has_no_emergency_line(world):
    w = world
    go(w, "Alleppey dec 12-14, 2 adults", answer("Sure, let me check."), live=True)
    assert "EMERGENCY ACTIVE" not in dynamic(w) and alerts(w) == []


def test_the_emergency_ends_only_when_the_guest_says_it_is_over(world):
    w = world
    go(w, "fire in the room", tool("talk_to_owner", reason="emergency", staff_note="fire"),
       answer("Please call 112 now."), live=True)
    go(w, "it is over now, the fire is out",
       tool("talk_to_owner", reason="emergency_over"), answer("Glad you are safe. How can I help with your stay?"),
       live=True)
    go(w, "Alleppey dec 12-14, 2 adults", answer("Sure, let me check."), live=True)  # the next turn's prompt
    assert "EMERGENCY ACTIVE" not in dynamic(w)


def test_the_safety_line_replaces_the_booking_step_while_an_emergency_is_active(world):
    w = world
    Enquiry(place=w.p1.id, language="en").save(w.repo, GUEST)
    conversation.set_emergency(w.bot, GUEST, "fire in the room")
    line = step_line(w.bot, GUEST, "en")
    assert "112" in line and "Please share these details" not in line

"""The per-person judgment rules are in the agent prompt (2026-12-05). The rules are general; this only checks they are there."""

from app.resort.agent.prompt import SYSTEM


def test_prompt_asks_one_thing_at_a_time_and_shows_only_the_chosen_option():
    text = " ".join(SYSTEM.split())  # the rules are wrapped over lines in the prompt
    assert "one question at a time" in text
    assert "Show only the stay type and package the guest chose" in text
    assert "Offer an add-on (get_add_ons lists this property's own) only when the guest asks" in text
    assert "reply in English by default" in text and "Never reply in Malayalam script or Tamil script" in text
    assert "others in English, or in Manglish or Tanglish when the guest writes in them. Never Malayalam or Tamil script." in text
    # package names come from the dashboard, so the prompt states the rule, not the names
    assert "the package whose nights equal the stay's nights" in text

"""Stay names, the stay question's asked-marks, and the per-person price (no room or unit check).

These use plain objects and the package helpers only, so they do not need the database, Cashfree or the AI.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.resort import packages
from app.resort.agent.state import Enquiry
from app.resort.agent.tools import AgentTools


def _doc(stays=None, packages_=None):
    stays = stays if stays is not None else [
        {"id": "aframe", "name": "A-Frame", "enabled": True, "units": 2, "min_adults": 1, "max_adults": 3},
        {"id": "tent", "name": "Tent", "enabled": True, "units": 4, "min_adults": 1, "max_adults": 2},
        {"id": "old", "name": "Old Cabin", "enabled": False, "units": 1, "min_adults": 1, "max_adults": 2},
    ]
    packages_ = packages_ if packages_ is not None else [
        {"id": "p2", "name": "2 Nights / 3 Days", "nights": 2, "enabled": True, "advance_pct": 50,
         "rates": {"aframe": 3000, "tent": 2500}},
    ]
    return {"packages": packages_, "stays": stays}


class _Out:
    """Stands in for the outbox: records the keys and the texts it was given."""

    def __init__(self):
        self.keys = []
        self.texts = []

    def text(self, key, text):
        self.keys.append(key)
        self.texts.append(text)


def _tools_stub(out=None):
    """An AgentTools without a bot: only the methods under test are used."""
    stub = AgentTools.__new__(AgentTools)
    stub.out = out or _Out()
    return stub


# ----------------------------------------------------------------- stay names

def test_stay_names_match_loosely():
    doc = _doc()
    for said in ["A-Frame", "a frame", "a-frame", "aframe", "A FRAME", "aframe "]:
        assert packages.stay_for(doc, said)["id"] == "aframe", said
    for said in ["Tent", "tent", " TENT "]:
        assert packages.stay_for(doc, said)["id"] == "tent", said


def test_stay_name_that_is_not_a_stay_matches_nothing():
    doc = _doc()
    assert packages.stay_for(doc, "actually tent") is None  # the AI maps the wording; code never guesses
    assert packages.stay_for(doc, "") is None
    assert packages.stay_for(doc, "   ") is None


def test_disabled_stay_is_never_matched():
    assert packages.stay_for(_doc(), "Old Cabin") is None


# ----------------------------------------------------------------- asked-marks

def test_stay_question_is_asked_once_then_stops_without_unclear_reply():
    tools = _tools_stub()
    enq = Enquiry()
    assert tools._ask_stay_once(enq, ["A-Frame", "Tent"], False) is True
    assert enq.asked == {"stay": 1}
    assert tools.out.texts == ["Which stay would you like: A-Frame or Tent?"]
    # a later message with no stay and no unclear flag: no question again
    tools.out = _Out()
    assert tools._ask_stay_once(enq, ["A-Frame", "Tent"], False) is False
    assert tools.out.texts == []


def test_unclear_reply_gets_one_different_form_then_stops():
    tools = _tools_stub()
    enq = Enquiry()
    tools._ask_stay_once(enq, ["A-Frame", "Tent"], False)  # first question
    tools.out = _Out()
    assert tools._ask_stay_once(enq, ["A-Frame", "Tent"], True) is True  # 'ok' → one different form
    assert tools.out.texts == ["Would you like A-Frame or Tent? Just tell me which one."]
    assert enq.asked == {"stay": 2}
    tools.out = _Out()
    assert tools._ask_stay_once(enq, ["A-Frame", "Tent"], True) is False  # then stop asking
    assert tools.out.texts == []


def test_stay_question_is_never_sent_twice_in_one_turn():
    out = _Out()
    out.keys.append("ask_stay")  # already sent this turn
    tools = _tools_stub(out)
    enq = Enquiry()
    assert tools._ask_stay_once(enq, ["Tent"], False) is False
    assert enq.asked == {}


def test_asked_marks_survive_save_and_load():
    enq = Enquiry(asked={"stay": 1}, touched_at="2026-12-07T10:00:00+05:30")
    again = Enquiry.from_dict(enq.to_dict())
    assert again.asked == {"stay": 1}
    assert again.touched_at == "2026-12-07T10:00:00+05:30"


# ----------------------------------------------------------------- per-person price

def _prop(doc):
    return SimpleNamespace(id="kanth", packages=doc)


def _price(enq, doc):
    stub = _tools_stub()
    stub._result = lambda ok, facts, start, e, note: {"ok": ok, "facts": facts, "note": note}
    return stub._per_person_price(_prop(doc), enq, 0)["facts"]


def _enq(**kw):
    base = dict(place="kanth", check_in=__import__("datetime").date(2026, 12, 19),
                check_out=__import__("datetime").date(2026, 12, 21), adults=3, per_person=True)
    base.update(kw)
    return Enquiry(**base)


def test_price_without_a_chosen_stay_shows_both_rates_and_no_total():
    doc = _doc()
    facts = _price(_enq(), doc)
    rates = {row["stay"]: row["rate_per_person"] for row in facts["prices"]}
    assert rates == {"A-Frame": 3000, "Tent": 2500}
    assert all("total" not in row for row in facts["prices"])
    assert facts["total_shown"] is False


def test_total_is_rate_times_adults_only_after_the_glimpse():
    doc = _doc()
    facts = _price(_enq(stay_type="tent", package_shown="p2"), doc)
    assert facts["total_shown"] is True
    assert facts["prices"] == [{"stay": "Tent", "rate_per_person": 2500, "total": 2500 * 3}]


def test_stay_chosen_but_no_glimpse_yet_shows_rate_only():
    facts = _price(_enq(stay_type="aframe"), _doc())
    assert facts["prices"] == [{"stay": "A-Frame", "rate_per_person": 3000}]
    assert facts["total_shown"] is False


def test_price_for_nights_with_no_package_quotes_nothing():
    enq = _enq(check_out=__import__("datetime").date(2026, 12, 23))  # 4 nights
    facts = _price(enq, _doc())
    assert "prices" not in facts
    assert facts["nights"] == 4


def test_price_never_runs_a_room_or_unit_check(monkeypatch):
    """The per-person price must not call the room planner or the unit check."""
    def boom(*a, **k):
        raise AssertionError("availability check was run for a price question")
    monkeypatch.setattr(AgentTools, "_plan", boom, raising=False)
    monkeypatch.setattr(AgentTools, "_units_fit", boom, raising=False)
    monkeypatch.setattr(AgentTools, "_free_units", boom, raising=False)
    facts = _price(_enq(), _doc())
    assert facts["prices"]

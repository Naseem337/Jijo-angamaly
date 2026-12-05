"""The Jeep Safari style add-on (2026-12-05): stored in the editor's "Add-ons" section, read by the agent only when the guest
asks, and never part of the package total. Uses the Kanthalloor test setup from test_kanthalloor_packages."""

from __future__ import annotations

from dataclasses import replace

from app.resort import packages
from app.resort.agent.state import Enquiry
from test_bot import GUEST, world  # noqa: F401  (fixture)
from test_kanthalloor_packages import call, prop, setup

JEEP = "₹3,000 per jeep, 8-person capacity"


def save_add_on(w, *, enabled: bool) -> None:
    doc = setup(w)
    packages.apply(doc, "sec_add", {"title": "Add-ons"})
    sec = doc["sections"][-1]
    packages.apply(doc, "field_add", {"sec": sec["id"], "label": "Jeep Safari", "type": "text"})
    field = sec["fields"][-1]
    packages.apply(doc, "field_save", {"sec": sec["id"], "field": field["id"], "label": "Jeep Safari", "type": "text",
                                       "value": JEEP, "description": "", "enabled": "on" if enabled else ""})
    w.repo.save_property(replace(prop(w), packages=doc))
    Enquiry(place=w.p2.id).save(w.repo, GUEST)


def test_the_agent_reads_only_the_enabled_add_on_text_and_never_adds_it_to_the_total(world):  # noqa: F811
    save_add_on(world, enabled=True)
    res, _ = call(world, "get_add_ons")
    assert res["ok"] is True
    assert res["facts"]["add_ons"] == [{"name": "Jeep Safari", "value": JEEP, "description": ""}]
    assert "not part of the package total" in res["note"]


def test_a_switched_off_add_on_is_not_offered(world):  # noqa: F811
    save_add_on(world, enabled=False)
    res, _ = call(world, "get_add_ons")
    assert res["ok"] is False and res["facts"]["problem"] == "no add-ons saved"

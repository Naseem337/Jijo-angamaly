"""Owner-configured durations and times, refused blank times, package edit conflicts, and the agent's enquiry after a
dashboard edit. Five targeted tests. Razorpay and WhatsApp are not called: only the saved database values are checked."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import unquote

from app.resort import packages
from app.resort.dashboard.deps import BASE
from owner_settings import Property
from test_bot import world  # noqa: F401  (fixture)
from test_dashboard import env, login  # noqa: F401  (fixture)
from test_kanthalloor_packages import call, contact, prop, setup


def _ver(repo, p) -> str:
    return str(repo.get_property(p.id).packages_version)


def _url(p) -> str:
    return f"{BASE}/properties/{p.id}/packages/action"


def _property_form(p, **changes) -> dict:
    return {"csrf": "", "name": p.name, "advance_pct": "50", "gst_pct": "0", "active": "on",
            "checkin_time": p.checkin_time, "checkout_time": p.checkout_time, "invoice_prefix": "TST",
            "adult_min_age": "6", **changes}


# ----------------------------------------------------------------------------- 1. durations and property times persist

def test_1_configured_package_durations_and_property_times_persist(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    client.post(_url(p2), data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_add", "name": "Three nights",
                                "nights": "3"})
    doc = packages.doc_of(repo.get_property(p2.id))
    assert [pk["nights"] for pk in doc["packages"]] == [3]  # a duration the code never listed, saved as configured
    client.post(f"{BASE}/properties/{p2.id}", data=_property_form(p2, checkin_time="13:30", checkout_time="10:15", pricing="per_person",
                                                                  csrf=token))
    saved = repo.get_property(p2.id)
    assert (saved.checkin_time, saved.checkout_time) == ("13:30", "10:15")


# ----------------------------------------------------------------------------- 2. missing times block the save

def test_2_blank_check_in_or_out_time_refuses_the_save_and_keeps_the_saved_times(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    before = (repo.get_property(p1.id).checkin_time, repo.get_property(p1.id).checkout_time)
    resp = client.post(f"{BASE}/properties/{p1.id}", data=_property_form(p1, csrf=token, checkin_time="",
                                                                          checkout_time="11:00"))
    assert "Check-in" in unquote(str(resp.url))  # a clear message, not a silent 14:00
    assert (repo.get_property(p1.id).checkin_time, repo.get_property(p1.id).checkout_time) == before


# ----------------------------------------------------------------------------- 3. concurrent edits are detected

def test_3_a_stale_package_form_is_refused_without_losing_the_newer_save_and_can_be_retried(env):
    repo, app, (p1, p2, rt1, rt2) = env
    admin_a, token_a = login(app)
    admin_b, token_b = login(app)
    admin_a.post(_url(p2), data={"csrf": token_a, "base_version": _ver(repo, p2), "action": "pkg_add", "name": "Two nights",
                                 "nights": "2"})
    pkg_id = packages.doc_of(repo.get_property(p2.id))["packages"][0]["id"]
    loaded = _ver(repo, p2)  # both administrators open the page at this version
    admin_a.post(_url(p2), data={"csrf": token_a, "base_version": loaded, "action": "pkg_save", "id": pkg_id,
                                 "name": "Two nights", "nights": "2", "description": "A's text", "advance_pct": "50"})
    assert _ver(repo, p2) != loaded
    stale = admin_b.post(_url(p2), data={"csrf": token_b, "base_version": loaded, "action": "pkg_save", "id": pkg_id,
                                         "name": "B's name", "nights": "2", "description": "B's text", "advance_pct": "30"})
    assert "Someone" in unquote(str(stale.url))  # the conflict message
    current = packages.doc_of(repo.get_property(p2.id))["packages"][0]
    assert (current["description"], current["advance_pct"], current["name"]) == ("A's text", 50, "Two nights")  # A's save kept
    admin_b.post(_url(p2), data={"csrf": token_b, "base_version": _ver(repo, p2), "action": "pkg_save", "id": pkg_id,
                                 "name": "B's name", "nights": "2", "description": "B's text", "advance_pct": "30"})
    retried = packages.doc_of(repo.get_property(p2.id))["packages"][0]
    assert (retried["name"], retried["advance_pct"]) == ("B's name", 30)  # after a reload, B's change saves


# ----------------------------------------------------------------------------- 4. a stale property save cannot overwrite packages

def test_4_a_stale_property_save_cannot_overwrite_newer_package_data(world):
    repo = world.repo
    p = repo.save_property(Property("Stale check"))
    stale = repo.get_property(p.id)  # loaded before the package save
    newer = {"packages": [{"id": "PK-1", "name": "Newer"}], "stays": [], "sections": [], "bbq": {}}
    repo.save_package_doc(p.id, newer, expected_version=0)
    stale.name = "Renamed by a stale form"
    repo.save_property(stale)  # the stale copy still has the old packages and version
    fresh = repo.get_property(p.id)
    assert fresh.name == "Renamed by a stale form"  # the rest of the property is saved
    assert fresh.packages["packages"][0]["name"] == "Newer" and fresh.packages_version == 1  # packages untouched


# ----------------------------------------------------------------------------- 5. the agent's enquiry uses the saved edit

def test_5_a_dashboard_price_change_reaches_the_next_enquiry(world):
    w = world
    doc = setup(w)
    tent = packages.stay_for(doc, "Tent")
    packages.package_for(doc, 2)["rates"][tent["id"]] = 3600  # the owner raises the Tent rate in the dashboard
    w.repo.save_package_doc(w.p2.id, doc, expected_version=prop(w).packages_version)
    res, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                           "adults": 2, "stay_type": "Tent"},
                     said="Kanthalloor 10 nov to 12 nov 2 persons tent")
    res, sent = call(w, "update_enquiry", {"stay_type": "Tent"}, said="tent")  # the answer to 'Which one do you prefer ?'
    assert res["facts"]["stay"] == "Tent"
    _, sent = contact(w)
    glimpse = next(text for key, text, _ in sent if key == "pkg_summary")  # the glimpse the guest sees, with the link
    assert "2 PAX x 3,600/Person = 7,200" in glimpse and "Total Cost - 7,200" in glimpse  # the saved rate x 2 adults

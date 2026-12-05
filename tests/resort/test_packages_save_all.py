"""One Save All for the package editor (2026-12-05): multi-section edits save together, one error or a stale version
saves nothing, removed rows go, new rows get real ids, photos are kept, the page has no per-item save buttons.

Nine focused tests. They call the real endpoint with a real (temporary) database."""

from __future__ import annotations

import re
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.resort import packages as P
from app.resort.dashboard import router
from app.resort.dashboard.deps import BASE, get_repo
from app.resort.db import hash_password
from app.resort.models import PER_PERSON, DashboardUser
from owner_settings import Property


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "resort.sqlite3"))
    repo = get_repo()
    repo.save_user(DashboardUser("owner@x.com", hash_password("owner-pass-1"), "Owner", "owner"))
    doc = P.empty_doc()
    stay = {**P._new_stay("Tent"), "id": "ST-tent", "kind": "Tent", "units": 15, "min_adults": 1, "max_adults": 3,
            "description": "Tent", "amenities": ["Washroom"]}
    pkg = {**P._new_package("1 Night / 2 Days", 1), "id": "PK-one", "description": "Two days", "advance_pct": 50,
           "rates": {"ST-tent": 1500}, "enabled": False, "photos": [{"ref": "/resort/media/keep-me.jpg", "caption": "Cover"}],
           "itinerary": [{"id": "DY-1", "title": "Day 1", "items": [
               {"id": "IT-a", "name": "2:30 PM Check-in", "description": ""},
               {"id": "IT-b", "name": "3:30 PM Trekking", "description": ""},
               {"id": "IT-c", "name": "6:30 PM Return", "description": ""}]},
               {"id": "DY-2", "title": "Day 2", "items": [{"id": "IT-d", "name": "12:00 PM Checkout", "description": ""}]}]}
    doc["stays"], doc["packages"] = [stay], [pkg]
    prop = Property("Vibes Kanthalloor", pricing=PER_PERSON)
    prop.packages, prop.packages_version = doc, 3
    prop = repo.save_property(prop)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(f"{BASE}/login", data={"email": "owner@x.com", "password": "owner-pass-1"})
    token = re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)
    return repo, client, token, prop


def save(client, token, version, pairs):
    body = [("csrf", token), ("base_version", str(version))] + list(pairs)
    return client.post(f"{BASE}/properties/{PROP}/packages/save-all", content=urlencode(body),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})


PROP = ""


def editor_pairs(pkg_name="1 Night / 2 Days"):
    """Exactly what the editor sends when nothing was changed (the saved state, in order)."""
    return [
        ("pk[PK-one][pos]", "0"), ("pk[PK-one][name]", pkg_name), ("pk[PK-one][nights]", "1"),
        ("pk[PK-one][advance_pct]", "50"), ("pk[PK-one][rate][ST-tent]", "1500"),
        ("pk[PK-one][description]", "Two days"), ("pk[PK-one][food]", ""), ("pk[PK-one][inclusions]", ""),
        ("pk[PK-one][exclusions]", ""), ("pk[PK-one][conditions]", ""),
        ("pk[PK-one][days][DY-1][pos]", "0"), ("pk[PK-one][days][DY-1][title]", "Day 1"),
        ("pk[PK-one][days][DY-1][items][IT-a][pos]", "0"), ("pk[PK-one][days][DY-1][items][IT-a][name]", "2:30 PM Check-in"),
        ("pk[PK-one][days][DY-1][items][IT-a][description]", ""),
        ("pk[PK-one][days][DY-1][items][IT-b][pos]", "1"), ("pk[PK-one][days][DY-1][items][IT-b][name]", "3:30 PM Trekking"),
        ("pk[PK-one][days][DY-1][items][IT-b][description]", ""),
        ("pk[PK-one][days][DY-1][items][IT-c][pos]", "2"), ("pk[PK-one][days][DY-1][items][IT-c][name]", "6:30 PM Return"),
        ("pk[PK-one][days][DY-1][items][IT-c][description]", ""),
        ("pk[PK-one][days][DY-2][pos]", "1"), ("pk[PK-one][days][DY-2][title]", "Day 2"),
        ("pk[PK-one][days][DY-2][items][IT-d][pos]", "0"), ("pk[PK-one][days][DY-2][items][IT-d][name]", "12:00 PM Checkout"),
        ("pk[PK-one][days][DY-2][items][IT-d][description]", ""),
        ("st[ST-tent][pos]", "0"), ("st[ST-tent][name]", "Tent"), ("st[ST-tent][kind]", "Tent"), ("st[ST-tent][units]", "15"),
        ("st[ST-tent][min_adults]", "1"), ("st[ST-tent][max_adults]", "3"), ("st[ST-tent][max_children]", ""),
        ("st[ST-tent][description]", "Tent"), ("st[ST-tent][amenities]", "Washroom"), ("st[ST-tent][inclusions]", ""),
        ("st[ST-tent][conditions]", ""),
        ("bbq[rate_per_kg]", ""), ("bbq[max_kg]", ""),
    ]


def replace_pair(pairs, key, value):
    return [(k, value if k == key else v) for k, v in pairs]


def test_multi_section_edits_save_in_one_request(env):
    global PROP
    repo, client, token, prop = env
    PROP = prop.id
    pairs = editor_pairs()
    pairs = replace_pair(pairs, "pk[PK-one][name]", "Lemon Grass Package")
    pairs = replace_pair(pairs, "pk[PK-one][days][DY-1][items][IT-b][name]", "4:00 PM Bramaram trekking")
    pairs = replace_pair(pairs, "st[ST-tent][units]", "12")
    pairs = replace_pair(pairs, "bbq[rate_per_kg]", "900")
    pairs = replace_pair(pairs, "bbq[max_kg]", "20")
    pairs = [p for p in pairs if p[0] != "pk[PK-one][days][DY-1][items][IT-c][name]"] + [
        ("pk[PK-one][days][DY-1][items][IT-c][name]", "6:30 PM Return")]
    resp = save(client, token, 3, pairs)
    assert resp.status_code == 200 and resp.json()["ok"] is True and resp.json()["version"] == 4
    saved = repo.get_property(prop.id).packages
    assert saved["packages"][0]["name"] == "Lemon Grass Package"
    assert [i["name"] for i in saved["packages"][0]["itinerary"][0]["items"]] == [
        "2:30 PM Check-in", "4:00 PM Bramaram trekking", "6:30 PM Return"]
    assert saved["stays"][0]["units"] == 12 and saved["bbq"] == {"rate_per_kg": 900, "max_kg": 20}
    assert saved["packages"][0]["photos"] == [{"ref": "/resort/media/keep-me.jpg", "caption": "Cover"}]  # photos kept


def test_added_removed_and_reordered_rows_save_together(env):
    global PROP
    repo, client, token, prop = env
    PROP = prop.id
    pairs = editor_pairs()
    # reorder: Day 2 first, then Day 1; in Day 1 the checkout item is appended as a new activity; trekking removed
    pairs = [p for p in pairs if "[IT-b]" not in p[0]]
    pairs = [(k, {"pk[PK-one][days][DY-2][pos]": "0", "pk[PK-one][days][DY-1][pos]": "1"}.get(k, v)) for k, v in pairs]
    pairs += [("pk[PK-one][days][new-x1][pos]", "2"), ("pk[PK-one][days][new-x1][title]", "Day 3"),
              ("pk[PK-one][days][new-x1][items][new-y1][pos]", "0"),
              ("pk[PK-one][days][new-x1][items][new-y1][name]", "5:00 AM Sunrise trekking"),
              ("pk[PK-one][days][new-x1][items][new-y1][description]", "")]
    resp = save(client, token, 3, pairs)
    body = resp.json()
    assert body["ok"] is True
    real_day, real_item = body["ids"]["new-x1"], body["ids"]["new-y1"]
    assert real_day.startswith("DY-") and real_item.startswith("IT-")
    days = repo.get_property(prop.id).packages["packages"][0]["itinerary"]
    assert [d["title"] for d in days] == ["Day 2", "Day 1", "Day 3"]
    assert [i["name"] for i in days[1]["items"]] == ["2:30 PM Check-in", "6:30 PM Return"]
    assert days[2]["items"][0]["name"] == "5:00 AM Sunrise trekking" and days[2]["items"][0]["id"] == real_item


def test_one_invalid_row_saves_nothing(env):
    repo, client, token, prop = env
    global PROP
    PROP = prop.id
    before = repo.get_property(prop.id).packages
    pairs = replace_pair(editor_pairs(), "pk[PK-one][days][DY-1][items][IT-a][name]", "")
    pairs = replace_pair(pairs, "st[ST-tent][units]", "99")  # a valid change elsewhere must not be saved either
    resp = save(client, token, 3, pairs)
    assert resp.status_code == 422 and any("needs a name" in e for e in resp.json()["errors"])
    after = repo.get_property(prop.id)
    assert after.packages == before and after.packages_version == 3


def test_stale_version_is_refused_and_nothing_changes(env):
    repo, client, token, prop = env
    global PROP
    PROP = prop.id
    resp = save(client, token, 2, replace_pair(editor_pairs(), "pk[PK-one][name]", "Changed by someone else"))
    assert resp.status_code == 409 and resp.json()["conflict"] is True
    stored = repo.get_property(prop.id)
    assert stored.packages["packages"][0]["name"] == "1 Night / 2 Days" and stored.packages_version == 3


def test_removing_a_package_deletes_it_on_save(env):
    repo, client, token, prop = env
    global PROP
    PROP = prop.id
    resp = save(client, token, 3, [("bbq[rate_per_kg]", ""), ("bbq[max_kg]", ""),
                                   ("st[ST-tent][name]", "Tent"), ("st[ST-tent][pos]", "0")])
    assert resp.status_code == 200 and resp.json()["ok"]
    assert repo.get_property(prop.id).packages["packages"] == []


def test_enabling_an_incomplete_package_is_refused(env):
    repo, client, token, prop = env
    global PROP
    PROP = prop.id
    pairs = replace_pair(editor_pairs(), "pk[PK-one][description]", "")
    pairs = pairs + [("pk[PK-one][enabled]", "on")]
    resp = save(client, token, 3, pairs)
    assert resp.status_code == 422 and any("description is missing" in e for e in resp.json()["errors"])
    assert repo.get_property(prop.id).packages["packages"][0]["enabled"] is False


def test_new_package_gets_a_real_id_and_rates_for_existing_stays(env):
    repo, client, token, prop = env
    global PROP
    PROP = prop.id
    pairs = editor_pairs() + [
        ("pk[new-p2][pos]", "1"), ("pk[new-p2][name]", "2 Nights / 3 Days"), ("pk[new-p2][nights]", "2"),
        ("pk[new-p2][advance_pct]", "50"), ("pk[new-p2][rate][ST-tent]", "3400"), ("pk[new-p2][description]", "Three days"),
        ("pk[new-p2][days][new-d9][pos]", "0"), ("pk[new-p2][days][new-d9][title]", "Day 1"),
        ("pk[new-p2][days][new-d9][items][new-i9][pos]", "0"), ("pk[new-p2][days][new-d9][items][new-i9][name]", "2:00 PM Check-in"),
    ]
    resp = save(client, token, 3, pairs)
    assert resp.status_code == 200 and resp.json()["ok"]
    new_pkg = repo.get_property(prop.id).packages["packages"][1]
    assert new_pkg["id"] == resp.json()["ids"]["new-p2"] and new_pkg["id"].startswith("PK-")
    assert new_pkg["rates"] == {"ST-tent": 3400} and new_pkg["nights"] == 2


def test_editor_page_has_one_save_and_no_per_item_buttons(env):
    repo, client, token, prop = env
    html = client.get(f"{BASE}/properties/{prop.id}/packages").text
    assert html.count('id="save-all"') == 1 and "Save All Changes" in html
    for old in ("Save day", "Save stay", "item_save", "day_save", "pkg_save", "stay_save"):
        assert old not in html, old
    # one "Save package" per package card (it saves the whole editor), and no other save text
    assert html.count("Save package") == html.count('data-act="save-pkg"') >= 2  # the card and the new-package template
    assert 'name="pk[PK-one][days][DY-1][items][IT-a][name]"' in html  # the activity is an editable field in the editor

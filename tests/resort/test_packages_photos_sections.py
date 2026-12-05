"""Phase 2 (2026-12-05): photos and custom sections save with Save All; a photo upload is validated; a bad section saves
nothing; a save that does not list photos keeps them; the property list has the labels the phone cards need.

Five focused tests. They call the real endpoints with a real (temporary) database."""

from __future__ import annotations

import io
import re
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.resort import packages as P
from app.resort.dashboard import router
from app.resort.dashboard.deps import BASE, get_repo
from app.resort.db import hash_password
from app.resort.models import PER_PERSON, DashboardUser
from owner_settings import Property


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), (90, 140, 110)).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "resort.sqlite3"))
    repo = get_repo()
    repo.save_user(DashboardUser("owner@x.com", hash_password("owner-pass-1"), "Owner", "owner"))
    stay = {**P._new_stay("Tent"), "id": "ST-tent", "kind": "Tent", "units": 15, "min_adults": 1, "max_adults": 3,
            "description": "Tent", "enabled": False}
    pkg = {**P._new_package("1 Night / 2 Days", 1), "id": "PK-one", "description": "Two days", "advance_pct": 50,
           "rates": {"ST-tent": 1500}, "photos": [{"ref": "/resort/media/keep-me.jpg", "caption": "Cover"}],
           "itinerary": []}
    doc = P.empty_doc()
    doc["stays"], doc["packages"] = [stay], [pkg]
    prop = Property("Vibes Kanthalloor", pricing=PER_PERSON)
    prop = repo.save_property(prop)
    repo.save_package_doc(prop.id, doc, 0)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(f"{BASE}/login", data={"email": "owner@x.com", "password": "owner-pass-1"})
    token = re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)
    return repo, client, token, prop


def base_pairs(extra=()):
    """What the editor sends for the saved package: name, the saved photo (with its listed marker), stay, BBQ."""
    return [
        ("pk[PK-one][pos]", "0"), ("pk[PK-one][name]", "1 Night / 2 Days"), ("pk[PK-one][nights]", "1"),
        ("pk[PK-one][advance_pct]", "50"), ("pk[PK-one][rate][ST-tent]", "1500"), ("pk[PK-one][description]", "Two days"),
        ("pk[PK-one][photos_listed]", "1"), ("pk[PK-one][photos][ph0][pos]", "0"),
        ("pk[PK-one][photos][ph0][ref]", "/resort/media/keep-me.jpg"), ("pk[PK-one][photos][ph0][caption]", "Cover"),
        ("st[ST-tent][pos]", "0"), ("st[ST-tent][name]", "Tent"), ("st[ST-tent][kind]", "Tent"), ("st[ST-tent][units]", "15"),
        ("st[ST-tent][min_adults]", "1"), ("st[ST-tent][max_adults]", "3"), ("st[ST-tent][description]", "Tent"),
        ("bbq[rate_per_kg]", ""), ("bbq[max_kg]", ""),
        *extra,
    ]


def save(client, token, version, pairs):
    from app.resort.dashboard.deps import BASE as B
    body = [("csrf", token), ("base_version", str(version))] + list(pairs)
    return client.post(f"{B}/properties/{PROP_ID[0]}/packages/save-all", content=urlencode(body),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})


PROP_ID = [""]


def test_photos_and_custom_sections_save_with_the_package(env, tmp_path):
    repo, client, token, prop = env
    PROP_ID[0] = prop.id
    up = client.post(f"{BASE}/properties/{prop.id}/packages/upload", data={"csrf": token},
                     files={"file": ("cover.jpg", _jpeg(), "image/jpeg")})
    assert up.status_code == 200 and up.json()["ok"] is True
    new_ref = up.json()["ref"]
    pairs = base_pairs([
        ("pk[PK-one][photos][new-ph1][pos]", "1"), ("pk[PK-one][photos][new-ph1][ref]", new_ref),
        ("pk[PK-one][photos][new-ph1][caption]", "Sunrise"),
        ("sec[_listed]", "1"), ("sec[new-s1][pos]", "0"), ("sec[new-s1][title]", "Things to carry"),
        ("sec[new-s1][enabled]", "on"),
        ("sec[new-s1][fields][new-f1][pos]", "0"), ("sec[new-s1][fields][new-f1][label]", "Entry fee"),
        ("sec[new-s1][fields][new-f1][type]", "price"), ("sec[new-s1][fields][new-f1][value]", "150"),
        ("sec[new-s1][fields][new-f2][pos]", "1"), ("sec[new-s1][fields][new-f2][label]", "Map"),
        ("sec[new-s1][fields][new-f2][type]", "image"), ("sec[new-s1][fields][new-f2][value]", new_ref),
    ])
    resp = save(client, token, 1, pairs)
    assert resp.status_code == 200 and resp.json()["ok"], resp.text
    saved = repo.get_property(prop.id).packages
    assert [p["caption"] for p in saved["packages"][0]["photos"]] == ["Cover", "Sunrise"]
    section = saved["sections"][0]
    assert section["title"] == "Things to carry" and section["id"] == resp.json()["ids"]["new-s1"]
    assert [(f["label"], f["value"]) for f in section["fields"]] == [("Entry fee", 150), ("Map", new_ref)]


def test_photo_upload_refuses_a_file_that_is_not_an_image(env):
    repo, client, token, prop = env
    up = client.post(f"{BASE}/properties/{prop.id}/packages/upload", data={"csrf": token},
                     files={"file": ("notes.txt", b"just some text", "text/plain")})
    assert up.status_code == 422 and up.json()["ok"] is False


def test_invalid_custom_section_saves_nothing(env):
    repo, client, token, prop = env
    PROP_ID[0] = prop.id
    before = repo.get_property(prop.id)
    pairs = base_pairs([
        ("pk[PK-one][name]", "Changed name"),  # a valid change elsewhere must not be saved either
        ("sec[_listed]", "1"), ("sec[new-s1][pos]", "0"), ("sec[new-s1][title]", ""), ("sec[new-s1][enabled]", "on"),
    ])
    resp = save(client, token, 1, pairs)
    assert resp.status_code == 422 and any("needs a title" in e for e in resp.json()["errors"])
    after = repo.get_property(prop.id)
    assert after.packages == before.packages and after.packages_version == before.packages_version


def test_save_without_photo_listing_keeps_saved_photos(env):
    repo, client, token, prop = env
    PROP_ID[0] = prop.id
    pairs = [p for p in base_pairs() if not p[0].startswith("pk[PK-one][photos]") and p[0] != "pk[PK-one][photos_listed]"]
    resp = save(client, token, 1, pairs)
    assert resp.status_code == 200 and resp.json()["ok"], resp.text
    assert repo.get_property(prop.id).packages["packages"][0]["photos"] == [
        {"ref": "/resort/media/keep-me.jpg", "caption": "Cover"}]


def test_property_list_has_the_labels_for_phone_cards(env):
    repo, client, token, prop = env
    html = client.get(f"{BASE}/properties").text
    assert 'class="mg-table pp-table card-cards"' in html
    for label in ("Town", "Room types", "From", "Status"):
        assert f'data-label="{label}"' in html, label

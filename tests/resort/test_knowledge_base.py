"""Knowledge base per property (owner, 2026-12-10): a button on the property page opens /properties/{id}/knowledge.

Saved entries go into Property.owner_answers, the same list the agent reads (FACTS + owner_answer tool)."""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.resort.dashboard import router
from app.resort.dashboard.deps import BASE, get_repo
from app.resort.db import hash_password
from app.resort.models import DashboardUser
from owner_settings import Property


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "resort.sqlite3"))
    repo = get_repo()
    repo.save_user(DashboardUser("owner@x.com", hash_password("owner-pass-1"), "Owner", "owner"))
    prop = repo.save_property(Property("Vibes Kanthalloor"))
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(f"{BASE}/login", data={"email": "owner@x.com", "password": "owner-pass-1"})
    token = re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)
    return repo, client, token, prop


def _form(token, rows):
    data = {"csrf": token}
    for i, (topic, examples, text) in enumerate(rows):
        data[f"k_id_{i}"] = ""
        data[f"k_topic_{i}"] = topic
        data[f"k_examples_{i}"] = examples
        data[f"k_text_{i}"] = text
    return data


def test_property_page_links_to_the_knowledge_base(env):
    _, client, _, prop = env
    page = client.get(f"{BASE}/properties/{prop.id}").text
    assert f"{BASE}/properties/{prop.id}/knowledge" in page
    assert "Knowledge base" in page


def test_save_stores_entries_on_the_property(env):
    repo, client, token, prop = env
    data = _form(token, [("Cooking", "cook, kitchen", "Guests may cook in the common kitchen."),
                         ("", "", ""),  # blank row ignored
                         ("Breakfast", "", "Breakfast is served at 8:30 AM.")])
    resp = client.post(f"{BASE}/properties/{prop.id}/knowledge", data=data, follow_redirects=False)
    assert resp.status_code == 303
    saved = repo.get_property(prop.id).owner_answers
    assert [a["topic"] for a in saved] == ["Cooking", "Breakfast"]
    assert saved[0]["text"] == "Guests may cook in the common kitchen."
    assert saved[0]["id"] and saved[1]["id"] and saved[0]["id"] != saved[1]["id"]


def test_a_cleared_row_deletes_its_entry(env):
    repo, client, token, prop = env
    client.post(f"{BASE}/properties/{prop.id}/knowledge",
                data=_form(token, [("Cooking", "", "Yes, cooking is allowed.")]), follow_redirects=False)
    client.post(f"{BASE}/properties/{prop.id}/knowledge", data=_form(token, [("", "", "")]), follow_redirects=False)
    assert repo.get_property(prop.id).owner_answers == []


def test_an_entry_missing_its_answer_is_refused(env):
    repo, client, token, prop = env
    resp = client.post(f"{BASE}/properties/{prop.id}/knowledge",
                       data=_form(token, [("Cooking", "", "")]), follow_redirects=False)
    assert resp.status_code == 303 and "toast=" in resp.headers["location"]
    assert repo.get_property(prop.id).owner_answers is None


def test_duplicate_topics_are_refused(env):
    repo, client, token, prop = env
    resp = client.post(f"{BASE}/properties/{prop.id}/knowledge",
                       data=_form(token, [("Cooking", "", "A"), ("cooking", "", "B")]), follow_redirects=False)
    assert "toast=" in resp.headers["location"]
    assert repo.get_property(prop.id).owner_answers is None


def test_the_page_shows_saved_entries_and_three_blank_rows(env):
    repo, client, token, prop = env
    client.post(f"{BASE}/properties/{prop.id}/knowledge",
                data=_form(token, [("Cooking", "", "Yes, cooking is allowed.")]), follow_redirects=False)
    page = client.get(f"{BASE}/properties/{prop.id}/knowledge").text
    assert "Yes, cooking is allowed." in page
    assert 'name="k_topic_3"' in page and 'name="k_topic_4"' not in page

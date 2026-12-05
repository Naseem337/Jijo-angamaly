"""The Owner answers section is gone from the resort dashboard (2026-12-05).

The stored data (Property.owner_answers) and the agent's owner_answer tool are untouched on purpose; these tests only
cover the dashboard side: no section, no routes, and saving the property form keeps the stored answers.
"""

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

ANSWER = {"id": "A1", "topic": "dining", "examples": "food", "text": "We serve Kerala meals."}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "resort.sqlite3"))
    repo = get_repo()
    repo.save_user(DashboardUser("owner@x.com", hash_password("owner-pass-1"), "Owner", "owner"))
    prop = repo.save_property(Property("Pozhiyoram Resort"))
    prop.owner_answers = [dict(ANSWER)]
    repo.save_property(prop)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(f"{BASE}/login", data={"email": "owner@x.com", "password": "owner-pass-1"})
    token = re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)
    return repo, client, token, prop


def test_property_page_has_no_owner_answers_section(env):
    _, client, _, prop = env
    page = client.get(f"{BASE}/properties/{prop.id}").text
    assert "Owner answers" not in page
    assert 'id="answers"' not in page
    assert "Add an owner answer" not in page


def test_owner_answer_routes_are_gone(env):
    _, client, token, prop = env
    add = client.post(f"{BASE}/properties/{prop.id}/answers", data={"csrf": token, "topic": "x", "text": "y"},
                      follow_redirects=False)
    delete = client.post(f"{BASE}/properties/{prop.id}/answers/A1/delete", data={"csrf": token},
                         follow_redirects=False)
    assert add.status_code == 404
    assert delete.status_code == 404


def test_stored_answers_survive_a_property_save(env):
    repo, client, token, prop = env
    form = {"csrf": token, "name": prop.name, "city": "Munnar", "checkin_time": "14:00", "checkout_time": "11:00",
            "advance_pct": "50", "gst_pct": "0", "invoice_prefix": "PZR", "adult_min_age": "6",
            "pricing_basis": "room", "active": "on", "pricing": "room", "staff_numbers": ""}
    client.post(f"{BASE}/properties/{prop.id}", data=form, follow_redirects=False)
    assert repo.get_property(prop.id).owner_answers == [ANSWER]  # data kept, not deleted by the form

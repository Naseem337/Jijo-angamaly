"""The one pricing-mode selector in the property form (2026-12-05): saved, mode-aware validation, and the switch guard.

Five focused tests. The agent's per-person and per-room quote flows are covered by the existing tests
(test_kanthalloor_packages.py, test_pricing_basis.py); this file covers the dashboard side and the mode switch.
"""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.resort.dashboard import router
from app.resort.dashboard.deps import BASE, get_repo, now_utc
from app.resort.dashboard.routes import today_ist
from app.resort.db import hash_password
from app.resort.models import PER_PERSON, Booking, DashboardUser
from owner_settings import Property, RoomType

PHONE = "+919847012345"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "resort.sqlite3"))
    repo = get_repo()
    repo.save_user(DashboardUser("owner@x.com", hash_password("owner-pass-1"), "Owner", "owner"))
    room_prop = repo.save_property(Property("Pozhiyoram Resort"))  # pricing "room", basis "room" (owner_settings test values)
    rt = repo.save_room_type(RoomType(room_prop.id, "Deluxe", units=2, base_rate=4000))
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post(f"{BASE}/login", data={"email": "owner@x.com", "password": "owner-pass-1"})
    token = re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)
    return repo, client, token, room_prop, rt


def save_form(token, prop, **overrides):
    """A complete property save as the form sends it. Overrides replace single fields (blank = field left empty)."""
    data = {"csrf": token, "name": prop.name, "city": "Munnar", "checkin_time": "14:00", "checkout_time": "11:00",
            "advance_pct": "50", "gst_pct": "0", "invoice_prefix": "PZR", "adult_min_age": "6",
            "pricing_basis": "room", "active": "on", "pricing": "room", "staff_numbers": ""}
    data.update(overrides)
    return data


def paid_booking(prop, rt, days_ahead: int) -> Booking:
    now = now_utc()
    d = today_ist() + timedelta(days=days_ahead)
    return Booking(prop.id, rt.id, PHONE, d, d + timedelta(days=2), 2, 0, 1, 8000, 4000, now, status="paid",
                   guest_name="Asha")


def test_pricing_mode_is_saved_and_reloads(env):
    repo, client, token, prop, _ = env
    resp = client.post(f"{BASE}/properties/{prop.id}", data=save_form(token, prop, pricing=PER_PERSON, pricing_basis=""),
                       follow_redirects=False)
    assert "Property saved" in unquote(resp.headers["location"])
    saved = repo.get_property(prop.id)
    assert saved.pricing == PER_PERSON
    assert saved.pricing_basis == "room"  # a package property keeps the charge already saved, nothing is cleared
    assert "Pricing mode" in client.get(f"{BASE}/properties/{prop.id}").text  # reloads with the selector


def hidden_flags(html: str) -> dict[str, bool]:
    """Each section/field tagged data-pricing-only, keyed by its id (or its mode when it has no id): True = hidden."""
    flags = {}
    for tag in re.findall(r"<(?:section|div|label|a)\b[^>]*data-pricing-only=[^>]*>", html):
        id_match = re.search(r'\bid="([^"]+)"', tag)
        mode = re.search(r'data-pricing-only="([^"]+)"', tag).group(1)
        key = id_match.group(1) if id_match else f"{mode}-field-{len(flags)}"
        flags[key] = re.search(r"\shidden[\s>]", tag) is not None
    return flags


def test_form_hides_the_other_mode_sections(env):
    repo, client, _, prop, _ = env
    room_page = client.get(f"{BASE}/properties/{prop.id}").text
    room_flags = hidden_flags(room_page)
    assert room_flags["rooms"] is False  # rooms and rates shown in room mode
    assert any(v for k, v in room_flags.items() if k.startswith("per_person-field")) is True  # package fields hidden
    assert "Manage packages, rates" not in room_page  # the packages link is shown only in the per-person mode

    prop.pricing = PER_PERSON
    repo.save_property(prop)
    person_page = client.get(f"{BASE}/properties/{prop.id}").text
    person_flags = hidden_flags(person_page)
    assert person_flags["rooms"] is True  # rooms and rates hidden
    assert any(v for k, v in person_flags.items() if k.startswith("room-field")) is True  # charge-per-room select hidden
    assert not any(v for k, v in person_flags.items() if k.startswith("per_person-field"))  # package fields visible
    assert "Manage packages, rates" in person_page


def test_room_mode_still_needs_the_charge_choice(env):
    repo, client, token, prop, _ = env
    resp = client.post(f"{BASE}/properties/{prop.id}", data=save_form(token, prop, pricing_basis=""), follow_redirects=False)
    assert "Choose whether" in unquote(resp.headers["location"])
    assert repo.get_property(prop.id).pricing_basis == "room"  # refused: the saved value is untouched


def test_mode_switch_refused_while_a_booking_is_open(env):
    repo, client, token, prop, rt = env
    booking = repo.add_manual_booking(paid_booking(prop, rt, days_ahead=10), now_utc())
    resp = client.post(f"{BASE}/properties/{prop.id}", data=save_form(token, prop, pricing=PER_PERSON, pricing_basis=""),
                       follow_redirects=False)
    assert "open bookings" in unquote(resp.headers["location"])
    assert repo.get_property(prop.id).pricing == "room"  # mode unchanged
    kept = repo.get_booking(booking.id)
    assert (kept.status, kept.total, kept.advance, kept.room_type_id) == ("paid", 8000, 4000, rt.id)


def test_mode_switch_allowed_after_stays_have_ended(env):
    repo, client, token, prop, rt = env
    old = repo.add_manual_booking(paid_booking(prop, rt, days_ahead=-5), now_utc())  # a stay that already ended does not block the switch
    resp = client.post(f"{BASE}/properties/{prop.id}", data=save_form(token, prop, pricing=PER_PERSON, pricing_basis=""),
                       follow_redirects=False)
    assert "Property saved" in unquote(resp.headers["location"])
    assert repo.get_property(prop.id).pricing == PER_PERSON
    assert repo.get_booking(old.id).total == 8000  # the historical booking snapshot is untouched

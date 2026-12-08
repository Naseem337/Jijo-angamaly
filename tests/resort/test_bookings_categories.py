"""The bookings list shows package bookings with room bookings, and filters by the owner's property categories.

No property or category name is written in the code: the tests make their own names, and a property added later with a
new category shows up without any code change.
"""

from datetime import date, datetime, timedelta, timezone

from app.resort.dashboard.deps import BASE, now_utc
from app.resort.models import PER_PERSON
from test_dashboard import PHONE, booking, env, login  # noqa: F401  (pytest fixture)
from owner_settings import Property, RoomType


def _package(prop, stay_id="ST-1", status="paid", guest="Ravi"):
    now = datetime.now(timezone.utc).isoformat()
    ci = date.today() + timedelta(days=20)
    return {"id": f"PB-{prop.id[-4:]}-{guest[:2].lower()}", "property_id": prop.id, "stay_id": stay_id, "status": status,
            "phone": PHONE, "guest_name": guest, "check_in": ci.isoformat(), "check_out": (ci + timedelta(days=2)).isoformat(),
            "nights": 2, "adults": 2, "package_id": "PK-1", "package_name": "2 Nights / 3 Days", "stay_name": "Tent",
            "total": 9000, "advance": 4500, "balance": 4500, "units": ["T1"], "occupancy": [], "link_minutes": 9,
            "hold_expires_at": now, "payment_id": "", "paid_amount": 4500 if status == "paid" else 0,
            "paid_at": now if status == "paid" else None, "created_at": now, "updated_at": now}


def test_package_and_room_bookings_share_one_list_and_categories_filter_them(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.group, p2.group = "Pozhiyoram", "Vibes"
    p2.pricing = PER_PERSON
    repo.save_property(p1)
    repo.save_property(p2)
    repo.create_hold(booking(p1, rt1, day=12, status="hold"), now_utc())
    repo.save_package_booking(_package(p2, guest="Ravi"))

    client, _ = login(app)
    everything = client.get(f"{BASE}/bookings").text
    assert "Ravi" in everything and PHONE in everything  # the package booking is in the main list
    assert "2 Nights / 3 Days" in everything and "Asha" in everything  # room booking and package booking side by side

    vibes = client.get(f"{BASE}/bookings?category=Vibes").text
    assert "Ravi" in vibes and "Asha" not in vibes
    pozhi = client.get(f"{BASE}/bookings?category=Pozhiyoram").text
    assert "Asha" in pozhi and "Ravi" not in pozhi
    assert "Pozhiyoram" in everything and "Vibes" in everything  # the category tabs come from the owner's names


def test_a_new_property_with_a_new_category_needs_no_code_change(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p1.group = "Pozhiyoram"
    repo.save_property(p1)
    new = repo.save_property(Property("Sea House", city="Varkala", group="Coastal"))
    rt = repo.save_room_type(RoomType(new.id, "Sea Room", units=1, base_rate=3000))
    repo.create_hold(booking(new, rt, day=15, status="hold"), now_utc())

    client, _ = login(app)
    assert "Coastal" in client.get(f"{BASE}/bookings").text  # the new category is a tab straight away
    assert "Asha" in client.get(f"{BASE}/bookings?category=Coastal").text


def test_status_filter_applies_to_package_rows(env):
    repo, app, (p1, p2, rt1, rt2) = env
    p2.pricing, p2.group = PER_PERSON, "Vibes"
    repo.save_property(p2)
    repo.save_package_booking(_package(p2, guest="Paid Guest", status="paid"))
    repo.save_package_booking(_package(p2, stay_id="ST-2", guest="Hold Guest", status="hold"))

    client, _ = login(app)
    paid = client.get(f"{BASE}/bookings?status=paid").text
    assert "Paid Guest" in paid and "Hold Guest" not in paid

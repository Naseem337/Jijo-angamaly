"""Package advance, accommodation types and pricing, image replacement, room preview: ten targeted tests.

Dashboard tests go through the real routes and the database; booking tests use the package code and the saved
database values. The Razorpay client is the fake (no network, no money).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from app.resort import availability as av
from app.resort import package_booking, packages
from app.resort.dashboard.deps import BASE
from app.resort.db import SoldOut
from owner_settings import RoomType
from test_bot import world  # noqa: F401  (fixture)
from test_dashboard import _png, env, login  # noqa: F401  (fixture)
from test_kanthalloor_packages import CI, CO, book, prop, quote, setup

ROOM_CI, ROOM_CO = date(2027, 1, 10), date(2027, 1, 12)


def _ver(repo, p) -> str:
    """The version a dashboard form loaded (the hidden base_version field)."""
    return str(repo.get_property(p.id).packages_version)


def _packages_url(p) -> str:
    return f"{BASE}/properties/{p.id}/packages/action"


# ----------------------------------------------------------------------------- 1. package advance saves and persists

def test_1_package_advance_saves_and_persists_per_package_and_not_on_the_property(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    url = _packages_url(p2)
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_add", "name": "Two nights", "nights": "2"})
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_add", "name": "One night", "nights": "1"})
    two, one = packages.doc_of(repo.get_property(p2.id))["packages"]
    property_before = repo.get_property(p2.id).advance_pct
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_save", "id": two["id"], "name": "Two nights", "nights": "2",
                           "advance_pct": "50"})
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_save", "id": one["id"], "name": "One night", "nights": "1",
                           "advance_pct": "25"})
    saved = packages.doc_of(repo.get_property(p2.id))["packages"]
    assert [pk["advance_pct"] for pk in saved] == [50, 25]  # each package keeps its own, in the database
    assert repo.get_property(p2.id).advance_pct == property_before  # the property's advance is untouched
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "pkg_save", "id": one["id"], "name": "One night", "nights": "1",
                           "advance_pct": "101"})  # out of range: refused, the saved 25 stays
    assert packages.doc_of(repo.get_property(p2.id))["packages"][1]["advance_pct"] == 25


# ----------------------------------------------------------------------------- 2. missing package advance blocks payment

def test_2_a_package_without_its_own_advance_is_not_priced_or_bookable(world):
    w = world
    setup(w, advance=50)
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = None  # the property still has 50 %: that must NOT be used
    w.repo.save_property(replace(prop(w), packages=doc, advance_pct=50))
    with pytest.raises(packages.PackageError, match="advance percentage"):
        quote(w, 2, "Tent")
    assert any("advance percentage" in msg for _, msg in packages.problems_of(packages.doc_of(prop(w))))
    with pytest.raises(packages.PackageError):
        book(w, "Tent")
    assert w.repo.list_package_bookings(w.p2.id) == []  # no units held


# ----------------------------------------------------------------------------- 3. existing bookings keep their snapshot

def test_3_existing_bookings_keep_advance_percentage_total_advance_and_balance(world):
    w = world
    setup(w, advance=30)
    before = book(w, "Tent")  # 2 nights, 2 adults x 3,400 = 6,800 at 30 %
    snap = {k: before[k] for k in ("advance_pct", "total", "advance", "balance")}
    assert snap == {"advance_pct": 30, "total": 6800, "advance": 2040, "balance": 4760}
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = 40
    doc["packages"][1]["rates"] = {}  # the package's rates are edited too (not sold any more)
    w.repo.save_property(replace(prop(w), packages=doc))
    stored = w.repo.get_package_booking(before["id"])
    assert {k: stored[k] for k in snap} == snap  # the booking keeps the figures it was priced with


# ----------------------------------------------------------------------------- 4. A-Frame and Tent save independently

def test_4_a_frame_and_tent_accommodation_types_save_independently(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    url = _packages_url(p2)
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "stay_add", "name": "A-Frame"})
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "stay_add", "name": "Tent"})
    a_frame, tent = packages.doc_of(repo.get_property(p2.id))["stays"]
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "stay_save", "id": a_frame["id"], "name": "A-Frame", "kind": "A-Frame",
                           "units": "3", "min_adults": "2", "max_adults": "3", "max_children": "1",
                           "amenities": "Balcony\nHeater", "description": "Glass front A-Frame", "enabled": "on"})
    client.post(url, data={"csrf": token, "base_version": _ver(repo, p2), "action": "stay_save", "id": tent["id"], "name": "Tent", "kind": "Camping tent",
                           "units": "15", "min_adults": "1", "max_adults": "3",
                           "max_children": "", "amenities": "", "description": "Canvas tent", "enabled": "on"})
    doc = packages.doc_of(repo.get_property(p2.id))
    saved_a, saved_t = doc["stays"]
    assert (saved_a["kind"], saved_a["units"], saved_a["min_adults"], saved_a["max_adults"], saved_a["max_children"]) \
        == ("A-Frame", 3, 2, 3, 1)
    assert saved_a["amenities"] == ["Balcony", "Heater"]
    assert (saved_t["kind"], saved_t["units"], saved_t["min_adults"], saved_t["max_adults"], saved_t["max_children"]) \
        == ("Camping tent", 15, 1, 3, None)  # "Other" keeps the owner's own name; the two never share settings
    assert saved_t["amenities"] == []
    page = client.get(f"{BASE}/properties/{p2.id}/packages").text  # the form shows the saved types as suggestions
    assert 'id="kind-options"' in page and '<option value="Camping tent">' in page and '<option value="A-Frame">' in page


# ----------------------------------------------------------------------------- 5. different accommodation prices

def test_5_different_accommodations_in_one_package_are_priced_separately(world):
    w = world
    setup(w, advance=50)  # 2-night package: Tent 3,400 per person, A-Frame 3,800 per person
    tent = quote(w, 2, "Tent")
    a_frame = quote(w, 2, "A-Frame")
    assert (tent["rate_pp"], tent["total"], tent["advance"]) == (3400, 6800, 3400)
    assert (a_frame["rate_pp"], a_frame["total"], a_frame["advance"]) == (3800, 7600, 3800)
    assert tent["total"] + a_frame["total"] == 14400  # each accommodation's own price, never the other's


# ----------------------------------------------------------------------------- 6. capacity and inventory are enforced

def test_6_capacity_and_units_are_enforced_before_a_booking_exists(world):
    w = world
    setup(w, advance=50)  # A-Frame: 3 units, 2 to 3 adults each
    with pytest.raises(packages.PackageError):
        quote(w, 2, "Tent", adults=46)  # 15 Tent units x 3 = 45 adults at most
    with pytest.raises(packages.PackageError):
        quote(w, 2, "A-Frame", adults=1)  # an A-Frame needs at least 2 adults
    for n in range(3):  # three A-Frame units, one group each
        book(w, "A-Frame", adults=2, phone=f"+91900000010{n}")
    with pytest.raises(SoldOut):
        book(w, "A-Frame", adults=2, phone="+919000000199")  # the fourth group finds no unit
    assert len(w.repo.list_package_bookings(w.p2.id)) == 3


# ----------------------------------------------------------------------------- 7. accommodation changes reach WhatsApp

def test_7_an_accommodation_change_is_the_text_a_new_enquiry_is_sent(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    doc = packages.empty_doc()
    packages.apply(doc, "stay_add", {"name": "A-Frame"})
    st = doc["stays"][-1]
    packages.apply(doc, "stay_save", {"id": st["id"], "name": "A-Frame", "kind": "A-Frame", "units": "3",
                                      "min_adults": "2", "max_adults": "3", "description": "Old text", "enabled": "on"})
    repo.save_property(replace(repo.get_property(p2.id), packages=doc))
    client.post(_packages_url(p2), data={"csrf": token, "base_version": _ver(repo, p2), "action": "stay_save", "id": st["id"], "name": "A-Frame Deluxe",
                                         "kind": "A-Frame", "units": "3", "min_adults": "2", "max_adults": "3",
                                         "amenities": "Sea view\nHot water", "description": "New text", "enabled": "on"})
    fresh = packages.doc_of(repo.get_property(p2.id))  # the enquiry reads the saved database values, not a copy in memory
    stay = packages.stay_for(fresh, "A-Frame Deluxe")
    assert stay is not None and packages.stay_for(fresh, "A-Frame") is None
    text = packages.stay_text(stay)
    assert "New text" in text and "Sea view" in text and "Hot water" in text and "Old text" not in text


# ----------------------------------------------------------------------------- 8. image replacement keeps caption and order

def test_8_replacing_an_image_keeps_its_caption_and_place_in_the_gallery(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    url = f"{BASE}/properties/{p1.id}/photos"
    client.post(url, data={"csrf": token, "action": "upload", "caption": "Beach"},
                files=[("photos", ("a.png", _png(), "image/png")), ("photos", ("b.png", _png(), "image/png"))])
    first, second = repo.get_property(p1.id).photo_urls
    client.post(url, data={"csrf": token, "action": "caption", "ref": second, "caption": "Sunset"})
    client.post(url, data={"csrf": token, "action": "replace", "ref": second},
                files=[("photos", ("c.png", _png(), "image/png"))])
    refs = repo.get_property(p1.id).photo_urls
    assert refs[0] == first and refs[1] != second and len(refs) == 2  # same place in the order
    new = refs[1]
    assert repo.photo_infos()[new]["caption"] == "Sunset"  # the caption moves to the new image
    assert client.get(second).status_code == 404  # the replaced image is removed


# ----------------------------------------------------------------------------- 9. room preview shows the saved data

def test_9_the_room_preview_shows_the_saved_room_details(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    rt = repo.save_room_type(replace(rt1, description="Sea facing deck", amenities="AC, balcony", max_adults=2,
                                     max_children=1, max_occupancy=3, base_rate=4000, advance_pct=40))
    page = client.get(f"{BASE}/properties/{p1.id}/rooms/{rt.id}").text
    assert 'id="preview"' in page
    assert "Sea facing deck" in page and "Amenities: AC, balcony" in page
    assert "Up to 3 guests" in page and "₹4,000 per night" in page


# ----------------------------------------------------------------------------- 10. room-based workflow is unaffected

def test_10_room_category_pricing_and_advance_are_unaffected_by_package_settings(world):
    w = world
    setup(w, advance=50)
    rt = w.repo.save_room_type(RoomType(w.p1.id, "Cottage", units=2, base_rate=2000, advance_pct=40))
    w.repo.save_property(replace(w.repo.get_property(w.p1.id), advance_pct=40))  # the property's one advance %
    prop_p1 = w.repo.get_property(w.p1.id)
    before = av.quote(prop_p1, rt, [], ROOM_CI, ROOM_CO, 1)
    assert (before.total, before.advance, before.advance_pct) == (4000, 1600, 40)
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = 10  # a package setting changes
    w.repo.save_property(replace(prop(w), packages=doc))
    after = av.quote(w.repo.get_property(w.p1.id), w.repo.get_room_type(rt.id), [], ROOM_CI, ROOM_CO, 1)
    assert (after.total, after.advance, after.advance_pct) == (4000, 1600, 40)  # the room category is independent

"""Kanthalloor package bookings: the advance percentage and BBQ settings, missing configuration, and normal booking behaviour.

Payments use the MOCK provider of the test world (MockPayments): no real Razorpay call is made."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.resort import package_booking, packages
from app.resort.agent.outbox import bot_outbox
from app.resort.agent.tools import AgentTools
from app.resort.db import SoldOut
from app.resort.models import PER_PERSON, ChatMessage
from app.resort.payments import PaymentEvent
from cashfree_fake import FakeCashfree
from test_bot import GUEST, world  # noqa: F401  (fixture)

CI, CO = date(2026, 11, 10), date(2026, 11, 12)  # 2 nights
ONE_NIGHT = date(2026, 11, 11)


def call(w, name, args=None, said=""):
    if said:
        w.repo.add_chat(ChatMessage(GUEST, "in", said, w.clock.now(), "text"))
    box = bot_outbox(w.bot, GUEST, dry_run=False)
    tools = AgentTools(w.bot, GUEST, box, guest_text=said or None)
    result = tools.call(name, {"language": "en", **(args or {})})
    box.flush()
    return result, [(i.key, i.text or "", list(i.refs)) for i in box.sent if i.kind != "marker"]


def contact(w, name: str = "Asha", mobile: str = "9847011111"):
    """The guest's name and mobile number -> confirm_package (the fake Cashfree makes the link)."""
    w.bot.payments = FakeCashfree().provider()
    return call(w, "confirm_package", {"guest_name": name, "mobile": mobile}, said=f"{name} {mobile}")


def setup(w, *, advance: int = 50, bbq: tuple[str, str] | None = ("900", "10")) -> dict:
    """Kanthalloor as the dashboard stores it: Tent (15 units, 1-3 adults), A-Frame (3 units, 2-3 adults), the four rates,
    the advance SAVED at `advance` %, and BBQ only if `bbq` = (rate per kg, limit) was saved."""
    doc = packages.empty_doc()
    for name, units, lo, hi in (("Tent", 15, 1, 3), ("A-Frame", 3, 2, 3)):
        packages.apply(doc, "stay_add", {"name": name})
        st = doc["stays"][-1]
        packages.apply(doc, "stay_save", {"id": st["id"], "name": name, "units": str(units), "min_adults": str(lo),
                                          "max_adults": str(hi), "description": f"{name} stay", "enabled": "on"})
    rates = {1: {"Tent": "1500", "A-Frame": "2000"}, 2: {"Tent": "3400", "A-Frame": "3800"}}
    for n in (1, 2):
        packages.apply(doc, "pkg_add", {"name": f"Package {n}N", "nights": str(n)})
        pkg = doc["packages"][-1]
        form = {"id": pkg["id"], "name": pkg["name"], "nights": str(n), "description": "Hills", "food": "Breakfast",
                "enabled": "on", "advance_pct": str(advance),  # the package's own advance (test value)
                **{f"rate_{st['id']}": rates[n][st["name"]] for st in doc["stays"]}}
        packages.apply(doc, "pkg_save", form)
        packages.apply(doc, "day_add", {"pkg": pkg["id"], "title": "Arrival"})
        packages.apply(doc, "item_add", {"pkg": pkg["id"], "day": pkg["itinerary"][-1]["id"], "name": "Tea walk"})
    if bbq:
        packages.apply(doc, "bbq_save", {"rate_per_kg": bbq[0], "max_kg": bbq[1]})
    w.repo.save_property(replace(w.p2, pricing=PER_PERSON, packages=doc, advance_pct=advance, advance_pct_set=True,
                                 package_link_minutes=9))  # the owner's saved link time (the test value)
    return doc


def prop(w):
    return w.repo.get_property(w.p2.id)


def book(w, stay_name: str, ci: date = CI, co: date = CO, *, adults: int = 2, bbq_kg: int = 0,
         phone: str = GUEST, name: str = "Asha"):
    p = prop(w)
    doc = packages.doc_of(p)
    return package_booking.create(w.bot, p, packages.package_for(doc, (co - ci).days), packages.stay_for(doc, stay_name),
                                  phone=phone, guest_name=name, check_in=ci, check_out=co, adults=adults,
                                  bbq_kg=bbq_kg, now=w.clock.now())


def quote(w, nights: int, stay_name: str, adults: int = 2, bbq_kg: int = 0, p=None):
    p = p or prop(w)
    doc = packages.doc_of(p)
    return packages.quote(doc, p, packages.package_for(doc, nights), packages.stay_for(doc, stay_name), adults, bbq_kg)


# ----------------------------------------------------------------------------- 1-2: the advance setting

def test_the_advance_must_be_saved_and_then_every_new_booking_uses_the_saved_percentage(world):
    """Package-level advance (2026-12): each package carries its own %, and the property's advance is never used."""
    w = world
    setup(w, advance=50)
    q = quote(w, 2, "Tent")  # 2 nights, 2 adults x 3,400 = 6,800, package 2N's own 50 %
    assert (q["total"], q["advance"], q["balance"]) == (6800, 3400, 3400)
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = None  # the owner never saved this package's advance
    w.repo.save_property(replace(prop(w), packages=doc, advance_pct=50))  # the property HAS 50 %: still not used
    with pytest.raises(packages.PackageError):
        quote(w, 2, "Tent")
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = 30
    w.repo.save_property(replace(prop(w), packages=doc))
    before = book(w, "Tent")
    doc = packages.doc_of(prop(w))
    packages.package_for(doc, 2)["advance_pct"] = 40  # the owner changes the package's advance
    w.repo.save_property(replace(prop(w), packages=doc))
    after = book(w, "Tent", phone="+919000000002")
    assert before["advance"] == 2040 and after["advance"] == 2720  # 30 % of 6,800, then 40 %
    assert w.repo.get_package_booking(before["id"])["advance"] == 2040  # the existing booking keeps its snapshot

def test_bbq_is_off_without_a_saved_limit_and_never_charged(world):
    w = world
    setup(w, bbq=None)  # no rate, no limit saved
    assert packages.bbq_offer(packages.doc_of(prop(w))) is None
    with pytest.raises(packages.PackageError):
        quote(w, 2, "Tent", bbq_kg=2)  # BBQ asked for: refused, never priced
    assert quote(w, 2, "Tent")["total"] == 6800  # without BBQ the price has no BBQ line
    with pytest.raises(ValueError):  # a rate but no limit is refused (both are needed, or neither)
        setup(w, bbq=("900", ""))


def test_bbq_turns_on_only_when_a_valid_limit_is_saved_and_invalid_values_are_refused(world):
    w = world
    doc = setup(w, bbq=None)
    for bad in ("0", "-3", "abc"):
        with pytest.raises(ValueError):
            packages.apply(doc, "bbq_save", {"rate_per_kg": "900", "max_kg": bad})
    packages.apply(doc, "bbq_save", {"rate_per_kg": "900", "max_kg": "10"})
    assert packages.bbq_offer(doc) == (900, 10)
    q = packages.quote(doc, prop(w), packages.package_for(doc, 2), packages.stay_for(doc, "Tent"), 2, bbq_kg=2)
    assert (q["bbq_amount"], q["total"]) == (1800, 8600)
    with pytest.raises(packages.PackageError):
        packages.quote(doc, prop(w), packages.package_for(doc, 2), packages.stay_for(doc, "Tent"), 2, bbq_kg=11)


def test_the_agent_never_offers_or_adds_bbq_while_it_is_off(world):
    w = world
    setup(w, bbq=None)
    res, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                           "adults": 2, "stay_type": "Tent", "bbq_kg": 3},
                     said="Kanthalloor 10 nov to 12 nov 2 persons tent bbq 3 kg")
    assert not any("BBQ" in text for _, text, _ in sent)
    res, sent = call(w, "update_enquiry", {"stay_type": "Tent", "bbq_kg": 3}, said="tent")  # the answer to the question
    assert res["facts"]["bbq"] is None and res["facts"]["bbq_kg"] == 0  # off: never offered, never charged
    assert not any("BBQ" in text for _, text, _ in sent)
    _, sent = contact(w)
    glimpse = next(text for key, text, _ in sent if key == "pkg_summary")
    assert "Total Cost - 6,800" in glimpse and "BBQ" not in glimpse  # 2 x 3,400, no BBQ charged


# ----------------------------------------------------------------------------- 6: missing configuration

def test_no_stay_switched_on_never_sends_a_blank_stay_question(world):
    w = world
    doc = setup(w)
    for st in doc["stays"]:
        st["enabled"] = False  # the owner switched every stay type off
    w.repo.save_property(replace(prop(w), packages=doc))
    res, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                           "adults": 2}, said="Kanthalloor 10 nov to 12 nov 2 persons")
    assert res["facts"]["problem"] == "no stay type is switched on"
    assert not any("team will confirm" in text for _, text, _ in sent)
    assert not any("Which one do you prefer" in text for _, text, _ in sent)
    assert not any(text.rstrip().endswith(": ?") for _, text, _ in sent)


def test_missing_stock_or_rate_refuses_the_booking_and_stores_nothing(world):
    w = world
    doc = setup(w)
    stay = packages.stay_for(doc, "A-Frame")
    stay["units"] = None  # the owner has not entered the A-Frame stock
    w.repo.save_property(replace(prop(w), packages=doc))
    with pytest.raises(packages.PackageError):
        book(w, "A-Frame")
    assert w.repo.list_package_bookings(w.p2.id) == []


# ----------------------------------------------------------------------------- 7: allocation rules

def test_tent_and_aframe_allocation_respects_min_max_and_stock(world):  # noqa: ARG001 (pure rules)
    assert packages.allocate(1, 15, 1, 3) == [1]
    assert packages.allocate(4, 15, 1, 3) == [2, 2]
    assert packages.allocate(45, 15, 1, 3) == [3] * 15
    with pytest.raises(packages.PackageError):
        packages.allocate(46, 15, 1, 3)
    with pytest.raises(packages.PackageError):
        packages.allocate(1, 3, 2, 3)  # an A-Frame needs at least 2 adults
    assert packages.allocate(7, 3, 2, 3) == [3, 2, 2]
    with pytest.raises(packages.PackageError):
        packages.allocate(10, 3, 2, 3)  # 4 A-Frames needed, 3 in stock


# ----------------------------------------------------------------------------- 8-10: normal booking behaviour

def test_a_normal_package_booking_overlap_and_expired_hold_release_its_units(world):
    w = world
    setup(w)
    for i in range(3):
        book(w, "A-Frame", phone=f"+9190000000{i}")
    with pytest.raises(SoldOut):
        book(w, "A-Frame", phone="+919000000009")  # all 3 A-Frames are held for the night
    book(w, "A-Frame", CO, date(2026, 11, 13), phone="+919000000008")  # checkout day shares no night
    later = w.clock.now() + timedelta(minutes=w.bot.config.hold_minutes + 1)
    assert package_booking.release_holds(w.bot, later) == 4
    assert book(w, "A-Frame", phone="+919000000009")["status"] == "hold"


def test_the_mock_payment_link_is_tied_to_the_booking_and_a_verified_payment_confirms_it_once(world):
    w = world
    setup(w)
    fake = FakeCashfree()
    w.bot.payments = fake.provider()  # the real client, against the fake API: no mock link
    now = w.clock.now()
    pb = package_booking.start_payment(w.bot, prop(w), book(w, "A-Frame", ONE_NIGHT, adults=3), now)  # 3 x 2,000 = 6,000
    link = fake.created[-1]
    assert link["reference_id"] == pb["id"] and link["amount"] == pb["advance"] * 100 == 300000
    assert pb["payment_link_id"] == link["id"]
    assert package_booking.handle_event(w.bot, PaymentEvent("paid", link["id"], pb["id"], "p1", 1000), now) == "amount mismatch"
    assert w.repo.get_package_booking(pb["id"])["status"] == "hold"
    paid = PaymentEvent("paid", link["id"], pb["id"], "p1", 3000)
    assert package_booking.handle_event(w.bot, paid, now) == "paid"
    assert package_booking.handle_event(w.bot, paid, now) == "already paid"
    assert w.repo.get_package_booking(pb["id"])["status"] == "paid"


def test_kanthalloor_asks_no_rooms_while_the_room_workflow_of_pozhiyoram_is_unchanged(world):
    w = world
    setup(w)
    res, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-11",
                                           "adults": 2}, said="Kanthalloor 10 nov to 11 nov 2 persons")
    assert res["next_step"] == "ask_stay" and not any("How many rooms" in t for _, t, _ in sent)
    res, sent = call(w, "update_enquiry", {"place": "Alleppey", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                           "adults": 2}, said="Alleppey 10 nov to 12 nov 2 persons")
    assert res["next_step"] == "ask_rooms" and any("How many rooms would you need?" in t for _, t, _ in sent)


def test_package_knowledge_is_in_the_facts_every_turn(world):
    # the agent reads each ON package's itinerary and each ON stay's description as its knowledge base (facts.py)
    from app.resort.agent.facts import build_facts
    w = world
    setup(w)
    facts = build_facts(w.bot)
    assert "PACKAGE KNOWLEDGE" in facts
    assert "PACKAGE 'Package 2N' (2 night(s) / 3 days):" in facts and "Tea walk" in facts
    assert "STAY 'Tent' (" in facts and "Tent stay" in facts


# ----------------------------------------------------------------------------- the owner's order (2026-12-15)

def stays_with_photos(w, n=5):
    """Kanthalloor with n photos for each stay and the food menu (common text) saved."""
    from test_agent_photos import PNG
    from app.resort import photos as ph
    doc = setup(w)
    for st in doc["stays"]:
        st["photos"] = [{"ref": ph.save_photo(PNG + st["name"].encode() + bytes([i])), "caption": ""} for i in range(n)]
    doc["common_text"] = "Food menu"
    w.repo.save_property(replace(prop(w), packages=doc))
    return doc, packages.package_for(doc, 2), packages.stay_for(doc, "Tent"), packages.stay_for(doc, "A-Frame")


DATES = {"place": "Kanthalloor", "check_in": CI.isoformat(), "check_out": CO.isoformat(), "adults": 2}


def test_dates_send_the_package_then_every_photo_of_each_stay_then_the_question_then_the_glimpse(world):
    """Owner, 2026-12-15: dates and adults known -> the package for the nights (description, itinerary, food menu), ALL
    photos of each free stay under its name, then 'Which one do you prefer ?'. The pick -> only the name / mobile ask
    (no 'yes'); the name and mobile -> the glimpse of the enquiry in the room layout, then the payment link."""
    w = world
    doc, pkg, tent, aframe = stays_with_photos(w)
    res, sent = call(w, "update_enquiry", DATES, said="Kanthalloor 10 nov to 12 nov 2 persons")
    assert [k for k, _, _ in sent] == [f"package:{pkg['id']}", f"itinerary:{pkg['id']}", "common_data",
                                       f"stay_label:{tent['id']}", f"stay_photos:{tent['id']}",
                                       f"stay_label:{aframe['id']}", f"stay_photos:{aframe['id']}", "ask_stay"]
    assert len(sent[4][2]) == len(sent[6][2]) == 5 and sent[-1][1] == "Which one do you prefer ?\nTent or A-Frame"
    assert res["next_step"] == "ask_stay"
    res, sent = call(w, "update_enquiry", {**DATES, "stay_type": "A-Frame"}, said="A-Frame")
    assert [k for k, _, _ in sent] == ["ask_contact"]  # no package, photos or price again: only the name / mobile ask
    assert res["facts"]["stay"] == "A-Frame" and "yes" not in res["note"].lower().replace("never ask for a yes", "")
    assert "total" not in res["facts"] and res["next_step"] == "confirm_stay"  # no amount before the glimpse
    res, sent = contact(w)
    assert [k for k, _, _ in sent] == ["pkg_summary", "pay"]
    assert sent[0][1] == ("Following are the glimpse of your enquiry,\n\n98470 11111\n"
                          "Check in - 10th Nov 26\nCheck out - 12th Nov 26\n2 Nights\n2 PAX\n1 A-Frame\n*A-Frame*\n"
                          "*Package 2N*\nA-Frame - 2 PAX x 3,800/Person = 7,600\nTotal Cost - 7,600\n\n"
                          "As a procedure you may need to pay an advance to block the room.\n\nPay - 3,800\n\n"
                          "Balance can be paid during the time of check in.")
    assert sent[1][1].startswith("Please pay the advance using this link:")


def test_a_full_stay_is_said_the_free_one_offered_and_it_goes_ahead_only_after_the_guest_agrees(world):
    """Owner, 2026-12-15: one stay full for the dates -> code says so, sends the free one's photos and asks; nothing is
    priced or asked until the guest agrees. Their yes -> only the name / mobile ask."""
    w = world
    doc, pkg, tent, aframe = stays_with_photos(w)
    for i in range(3):  # all 3 A-Frames are taken on these dates
        book(w, "A-Frame", phone=f"+9190000000{i}")
    res, sent = call(w, "update_enquiry", {**DATES, "stay_type": "A-Frame"}, said="Kanthalloor A-Frame 10 to 12 nov 2 persons")
    keys = [k for k, _, _ in sent]
    assert keys == [f"package:{pkg['id']}", f"itinerary:{pkg['id']}", "common_data", "stay_notice",
                    f"stay_label:{tent['id']}", f"stay_photos:{tent['id']}", "ask_stay"]
    assert sent[3][1] == "Sorry, A-Frame is not available for your dates. Tent is available."
    assert sent[-1][1] == "Would you like to go with Tent?"
    assert res["next_step"] == "ask_stay" and res["facts"]["stay_offered"] == "Tent" and "stay" not in res["facts"]
    from app.resort.agent.state import Enquiry
    assert "stay offered by code: Tent" in Enquiry.load(w.repo, GUEST).render()  # the AI reads a yes / ok as Tent
    res, sent = call(w, "update_enquiry", {**DATES, "stay_type": "Tent"}, said="ok")
    assert [k for k, _, _ in sent] == ["ask_contact"]  # photos already sent: only the name / mobile ask
    assert res["facts"]["stay"] == "Tent" and Enquiry.load(w.repo, GUEST).stay_offered is None


def test_a_stay_named_with_the_dates_still_gets_every_stay_and_the_question(world):
    """Owner, 2026-12-16: 'tent, 10-12 Nov, 2 adults' -> package details, every free stay's photos, 'Which one do you
    prefer ?'; the guest's answer to that question is the stay (then name and mobile)."""
    w = world
    setup(w)
    res, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                           "adults": 2, "stay_type": "Tent"}, said="Kanthalloor 10 nov to 12 nov 2 persons tent")
    keys = [k for k, _, _ in sent]
    assert res["next_step"] == "ask_stay" and keys[-1] == "ask_stay" and "ask_contact" not in keys
    assert next(t for k, t, _ in sent if k == "ask_stay").startswith("Which one do you prefer ?")
    res, sent = call(w, "update_enquiry", {"stay_type": "Tent"}, said="tent")
    assert res["facts"]["stay"] == "Tent" and "ask_contact" in [k for k, _, _ in sent]

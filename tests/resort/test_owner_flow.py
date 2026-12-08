"""The owner's whole flow with the LIVE room setup (Pozhiyoram: Basic -> Standard -> Tiny Cottage by priority, general
photos, Kanthalloor switched off) and the WORST AI (always silent). Owner, 2026-11-19: "please do what I said at all
times". Run with -s to print each transcript."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.core.clock import IST, FixedClock
from app.providers.llm import MockLLM
from app.resort import photos as ph
from app.resort.config import load_resort_config
from app.resort.db import ResortRepo
from app.resort.flow import BookingBot
from app.resort.models import Booking
from owner_settings import Property, RoomType
from app.resort.payments import MockPayments
from test_bot import STAFF, FakeWA, msg

PHONE = "+919000000001"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 50


@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "r.sqlite3"))
    monkeypatch.setattr(ph, "_shrink", lambda data: None)
    repo = ResortRepo(tmp_path / "r.sqlite3")
    pics = lambda tag, n: [ph.save_photo(PNG + tag.encode() + bytes([i])) for i in range(n)]  # noqa: E731
    general = pics("general", 12)
    p = repo.save_property(Property(
        "Pozhiyoram Resort", city="Alleppey", place="Pozhiyoram, Alleppey", advance_pct=50, staff_numbers=[STAFF],
        contact_numbers=["+919497861924"], photo_urls=general, meal_plan="Stay Only",
        intro="Your Beachfront Hideout Awaits!\n{room} - {price}/Night/Room",
        policies="*Cancellation Policy*", stay_info="Location and Wi-Fi"))
    repo.save_property(Property("Vibes Kanthalloor", city="Kanthalloor, Munnar", place="Kanthalloor", active=False))
    rooms = {}
    for name, prio, adults, rate in (("Beach View Basic Room", 1, 2, 3000),
                                     ("Beach View Standard Rooms at First Floor", 2, 3, 3000),
                                     ("2 Bedroom Tiny Kerala Cottage", 3, 3, 4000)):
        rooms[name.split()[0 if prio == 3 else 2]] = repo.save_room_type(RoomType(
            p.id, name, units=2, max_adults=adults, max_children=1, max_occupancy=3, base_rate=rate, priority=prio,
            photo_urls=pics(name, 9), room_list=[f"{prio}0{i}" for i in (1, 2)]))
    clock = FixedClock(datetime(2026, 11, 19, 10, 0, tzinfo=IST))
    llm = MockLLM()
    llm.script.extend([MockLLM.text("[no reply]")] * 300)  # the worst AI: silent on every turn
    wa = FakeWA()
    bot = BookingBot(load_resort_config(), repo, wa, MockPayments(), clock, llm=lambda: llm)
    return type("L", (), dict(repo=repo, bot=bot, wa=wa, prop=p, general=general, rooms=rooms, clock=clock, llm=llm))()


def chat(w, *texts):
    for text in texts:
        w.bot.handle(msg(PHONE, text))


def transcript(w) -> list[str]:
    """What the guest saw: texts, and each photo as 'PHOTO:<general|Basic|Standard|2>'."""
    owner = {r: "general" for r in w.general}
    for key, rt in w.rooms.items():
        owner.update({r: key for r in w.repo.get_room_type(rt.id).photo_urls})
    out = []
    for m in w.repo.list_chat(PHONE, limit=500):
        if m.direction == "out" and m.text.startswith("[photo] "):
            out.append("PHOTO:" + owner.get(m.text[8:], "?"))
        elif m.text != "[restart]":
            out.append(("GUEST: " if m.direction == "in" else "BOT: ") + m.text.split("\n")[0])
    print("\n".join(out))
    return out


def full(w, key, ci="2026-12-12", co="2026-12-14", rooms=2):
    rt = w.rooms[key]
    b = Booking(w.prop.id, rt.id, "+919000000009", date.fromisoformat(ci), date.fromisoformat(co), 2, 0, rooms,
                6000, 3000, w.clock.now(), status="paid")
    w.repo.create_hold(b, w.clock.now())


def photos(lines):
    return [x[6:] for x in lines if x.startswith("PHOTO:")]


def test_the_whole_flow_exactly_as_the_owner_said(live):
    w = live
    chat(w, "Hi", "Rooms", "Allepey", "dec 12 to dec 14, 2 people")
    lines = transcript(w)
    bot = [x for x in lines if x.startswith("BOT")]
    assert bot[:6] == ["BOT: Hi, How may I assist you?", "BOT: Sure, Kindly confirm the Location 📍",
                       "BOT: Please share these details:", "BOT: Yes, rooms are available for your dates.",
                       "BOT: For 2 persons: 1 room(s).", "BOT: Your Beachfront Hideout Awaits!"]
    assert photos(lines) == ["general"] * 12 + ["Basic"] * 9  # ALL general, then ONLY the free top-priority room
    assert lines[-1] == "BOT: Please share your name and mobile number to proceed."
    chat(w, "Test Guest", "9000000001")
    texts = w.wa.texts(PHONE)
    summary = next(x for x in texts if x.startswith("Following are the glimpse of your enquiry"))
    assert "Guest - Test Guest" in summary and "*Beach View Basic Room*" in summary and "Pay - 3,000" in summary
    assert texts[-1].startswith("Please pay the advance using this link:")
    assert not any("RB-" in x for x in texts)  # no booking id to the guest
    b = w.repo.list_bookings(phone=PHONE)[0]
    w.bot.mark_paid(booking_id=b.id)
    texts = w.wa.texts(PHONE)
    assert texts[-3].startswith("Following are the glimpse of your booking") and "*Booking Confirmed ✅*" in texts[-3]
    assert texts[-2:] == ["*Cancellation Policy*", "Location and Wi-Fi"]
    assert len(texts) == len(set(texts))  # nothing twice


def test_basic_full_only_standard_photos(live):
    w = live
    full(w, "Basic")
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert photos(transcript(w)) == ["general"] * 12 + ["Standard"] * 9


def test_basic_and_standard_full_only_cottage_photos(live):
    w = live
    full(w, "Basic")
    full(w, "Standard")
    chat(w, "Rooms", "Alleppey", "today 1 night 2 people")  # 'today' is read; dec 12 rooms are not in the way
    lines = transcript(w)
    assert "BOT: Yes, rooms are available for your dates." in lines
    full(w, "Basic", "2026-11-19", "2026-11-20")
    full(w, "Standard", "2026-11-19", "2026-11-20")
    chat(w, "restart", "Rooms", "Alleppey", "today 1 night 2 people")
    lines = transcript(w)
    assert photos(lines)[-9:] == ["2"] * 9  # the Tiny Cottage, the only free room today


def test_photo_requests_follow_priority_and_availability(live):
    w = live
    full(w, "Standard")  # Standard is full on the guest's dates
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    before = photos(transcript(w))
    assert before == ["general"] * 12 + ["Basic"] * 9
    chat(w, "standard room photos?")
    lines = transcript(w)
    assert photos(lines) == before and "BOT: Sorry, Beach View Standard Rooms at First Floor is not free on your dates." in lines
    chat(w, "other room photos")
    assert photos(transcript(w))[len(before):] == ["2"] * 9  # the next FREE room by priority: the cottage
    chat(w, "vere room photos undo")
    # the cottage's photos already went and it IS free: said plainly, never 'no other room is free' (2026-11-22)
    assert transcript(w)[-1] == ("BOT: Und, 2 Bedroom Tiny Kerala Cottage um ningalude dates-il free aanu. "
                                 "Ee room venamenkil parayoo.")


def test_kanthalloor_is_currently_not_available(live):
    w = live
    chat(w, "Rooms", "Kanthalloor")
    assert transcript(w)[-1] == "BOT: Sorry, Kanthalloor is currently not available."


def test_a_group_of_four_with_one_basic_left_gets_basic_plus_standard(live):
    w = live
    full(w, "Basic", rooms=1)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 4 people, 2 rooms")
    lines = transcript(w)
    assert photos(lines) == ["general"] * 12 + ["Basic"] * 9 + ["Standard"] * 9
    chat(w, "Asha 9847012345")
    summary = next(x for x in w.wa.texts(PHONE) if x.startswith("Following are the glimpse of your enquiry"))
    assert "*1 Beach View Basic Room + 1 Beach View Standard Rooms at First Floor*" in summary


def test_the_live_chat_other_and_available_rooms(live):
    """Live chat 2026-11-19: 'any other rooms so that I can see multiple rooms?' got 'Which one would you like?', and
    'send the photos of rooms that are available' got more Basic photos mixed with others."""
    w = live
    chat(w, "Hi bro")
    assert transcript(w)[-1] == "BOT: Hi, How may I assist you?"
    chat(w, "Rooms", "Alleppey", "Jan 14 to 17, 2 people")
    first = photos(transcript(w))
    assert first == ["general"] * 12 + ["Basic"] * 9  # ALL general photos, then ALL of the offered room's
    chat(w, "Is there any other rooms so that I can see multiple rooms?")
    lines = transcript(w)
    assert photos(lines)[len(first):] == ["Standard"] * 9 + ["2"] * 9  # every other FREE room, never general again
    assert not any("Which one" in x for x in lines)
    assert lines[-1] == "BOT: Please share your name and mobile number to proceed."
    chat(w, "please send the photos of rooms that are available")
    assert transcript(w)[-1] == "BOT: Sorry, no other room is free on your dates."  # all were shown: said plainly
    captions = [p for _, k, p in w.wa.to(PHONE) if k == "image"]
    assert len(captions) == len(photos(transcript(w)))


def test_other_room_one_at_a_time_then_resort_photos(live):
    w = live
    chat(w, "Rooms", "Alleppey", "Jan 14 to 17, 2 people")
    n = len(photos(transcript(w)))
    chat(w, "other room photos")
    assert photos(transcript(w))[n:] == ["Standard"] * 9  # one room: the next free by priority
    chat(w, "another room pics")
    assert photos(transcript(w))[n + 9:] == ["2"] * 9
    chat(w, "beach photos?")
    assert transcript(w)[-1] == "BOT: All the photos are sent above."  # general photos were all sent already



def test_every_uploaded_photo_is_sent_no_limit(live):
    """Client, 2026-11-19: no fixed number. 30 general and 25 room photos uploaded -> all 30, then all 25."""
    w = live
    more = [ph.save_photo(PNG + b"gen-extra" + bytes([i])) for i in range(18)]
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "photo_urls": w.general + more}))
    w.general = w.general + more
    rt = w.repo.get_room_type(w.rooms["Basic"].id)
    extra = [ph.save_photo(PNG + b"basic-extra" + bytes([i])) for i in range(16)]
    w.repo.save_room_type(RoomType(**{**rt.__dict__, "photo_urls": rt.photo_urls + extra}))
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert photos(transcript(w)) == ["general"] * 30 + ["Basic"] * 25


def _logged(w):
    return [m.text[len("[photo] "):] for m in w.repo.list_chat(PHONE, limit=500) if m.text.startswith("[photo] ")]


def test_each_room_number_has_its_own_photos_and_the_guest_gets_the_rooms_they_will_get(live):
    """Owner, 2026-11-19: photos per room number; the bot sends the photos of the exact room it will give."""
    w = live
    rt = w.repo.get_room_type(w.rooms["Basic"].id)  # top priority, rooms '101', '102'
    own = {n: [ph.save_photo(PNG + b"room" + n.encode() + bytes([i])) for i in range(2)] for n in rt.room_list}
    w.repo.save_room_type(RoomType(**{**rt.__dict__, "number_photos": own}))
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert _logged(w) == w.general + own["101"]  # room 101's own photos: not 102's, not the room type's
    chat(w, "room photos")
    assert not set(own["102"]) & set(_logged(w))  # never room 102's photos: this guest would not get 102
    b = Booking(w.prop.id, rt.id, "+919000000009", date(2026, 12, 12), date(2026, 12, 14), 2, 0, 1, 6000, 3000,
                w.clock.now(), status="paid")
    w.repo.create_hold(b, w.clock.now())  # 101 is now taken on those dates
    assert w.repo.get_booking(b.id).room_numbers == "101"
    chat(w, "restart", "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert _logged(w)[-2:] == own["102"]  # the next guest gets room 102, so 102's photos


def test_a_room_without_its_own_photos_falls_back_to_the_room_type_photos(live):
    w = live
    rt = w.repo.get_room_type(w.rooms["Basic"].id)
    own = [ph.save_photo(PNG + b"only102" + bytes([i])) for i in range(2)]
    w.repo.save_room_type(RoomType(**{**rt.__dict__, "number_photos": {"102": own}}))
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert _logged(w) == w.general + rt.photo_urls  # 101 has none of its own: the room type's photos


def test_room_type_photos_stay_on_the_type_when_the_app_restarts(tmp_path):
    """Owner, 2026-11-19 copied the type's photos to every room number; superseded by the 2026-11-27 rule (shared photos
    belong to the room type, and a room number keeps only its own). A restart changes nothing: nothing is lost or copied."""
    repo = ResortRepo(tmp_path / "m.sqlite3")
    rt = repo.save_room_type(RoomType("P", "Standard", units=2, photo_urls=["a.jpg", "b.jpg"], room_list=["108", "109"],
                                      number_photos={"109": ["own.jpg"]}))
    restarted = ResortRepo(tmp_path / "m.sqlite3").get_room_type(rt.id)
    assert restarted.photo_urls == ["a.jpg", "b.jpg"] and restarted.number_photos == {"109": ["own.jpg"]}


def _live_setup(w):
    """Today's live dashboard: Standard 1 (108, 109), Tiny Cottage 2 (103, 104), Basic 3 (106, 107)."""
    for key, prio, nums in (("Standard", 1, ["108", "109"]), ("2", 2, ["103", "104"]), ("Basic", 3, ["106", "107"])):
        rt = w.repo.get_room_type(w.rooms[key].id)
        w.repo.save_room_type(RoomType(**{**rt.__dict__, "priority": prio, "room_list": nums, "max_adults": 3}))


def test_standard_full_a_group_needing_4_rooms_gets_cottage_and_basic(live):
    """Owner, 2026-11-19: both Standard rooms booked, a client needs 4 rooms -> the remaining rooms: 2 Tiny Cottage
    + 2 Basic (by priority), one booking flow, and the room numbers 103, 104, 106, 107 on payment."""
    w = live
    _live_setup(w)
    full(w, "Standard")  # 108 and 109 are booked on 12-14 Dec
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people, 4 rooms")
    bk = w.repo.get_state(PHONE)["bk"]
    names = {rt.id: key for key, rt in w.rooms.items()}
    assert [(names[p["room_type_id"]], p["rooms"]) for p in bk["mix"]] == [("2", 2), ("Basic", 2)]
    assert "BOT: Yes, rooms are available for your dates." in transcript(w)
    chat(w, "Asha 9847012345")
    summary = next(x for x in w.wa.texts(PHONE) if x.startswith("Following are the glimpse of your enquiry"))
    assert "4 Rooms" in summary and "*2 x 2 Bedroom Tiny Kerala Cottage + 2 Beach View Basic Room*" in summary
    parts = w.repo.list_bookings(phone=PHONE)
    assert w.bot.mark_paid(booking_id=parts[0].id) == "paid"
    numbers = sorted(n for b in w.repo.list_bookings(phone=PHONE) for n in b.room_numbers.split(", "))
    assert numbers == ["103", "104", "106", "107"]
    confirmation = next(x for x in w.wa.texts(PHONE) if "Booking Confirmed" in x)
    assert "#103" in confirmation and "#107" in confirmation


def test_standard_full_8_people_no_room_count_gets_the_fewest_remaining_rooms(live):
    w = live
    _live_setup(w)
    full(w, "Standard")
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people")
    bk = w.repo.get_state(PHONE)["bk"]
    names = {rt.id: key for key, rt in w.rooms.items()}
    assert [(names[p["room_type_id"]], p["rooms"]) for p in bk["mix"]] == [("2", 2), ("Basic", 2)]  # 4 rooms at 2 per room


def _plan(w):
    names = {rt.id: key for key, rt in w.rooms.items()}
    bk = w.repo.get_state(PHONE)["bk"]
    if bk.get("mix"):
        return [(names[p["room_type_id"]], p["rooms"], p.get("beds", 0)) for p in bk["mix"]]
    return None


def test_8_people_get_4_rooms_at_2_per_room(live):
    """Owner, 2026-11-19: normally 2 persons per room. 8 people -> 4 rooms (Standard has 2 -> + 2 Tiny Cottage)."""
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people")
    assert _plan(w) == [("Standard", 2, 0), ("2", 2, 0)]
    # fewer rooms only when the guest asks; the note before the photos says the other way (owner 2026-11-20, 2026-11-24)
    assert ("For 8 persons, 4 rooms are needed (2 per room). Or 8 persons can stay in 3 room(s), up to 3 per room."
            ) in w.wa.texts(PHONE)
    assert "Do you need an extra bed?" not in w.wa.texts(PHONE)  # 2 + 2 + 2 + 2: no room holds 3
    assert not any("extra bed(s) added" in x for x in w.wa.texts(PHONE))


def test_fewer_rooms_only_when_asked_and_the_extra_bed_is_asked_never_added(live):
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people, 3 rooms")
    assert _plan(w) == [("Standard", 2, 0), ("2", 1, 0)]  # 3 + 3 + 2 adults: no bed added by itself
    texts = w.wa.texts(PHONE)
    line = "For 8 persons: 3 room(s)."
    assert line in texts and texts.count("Do you need an extra bed?") == 1  # two rooms hold 3 adults: asked once
    assert texts.index("Yes, rooms are available for your dates.") < texts.index(line) < texts.index("Do you need an extra bed?")
    assert texts[-1] == "Do you need an extra bed?" and "Please share your name and mobile number to proceed." not in texts
    chat(w, "Asha 9847012345")
    summary = next(x for x in w.wa.texts(PHONE) if x.startswith("Following are the glimpse of your enquiry"))
    assert "Extra Bed" not in summary and "3 Rooms" in summary  # nothing charged unless the guest says yes


def test_one_room_type_fewer_rooms_asked(live):
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 3 people")
    assert w.repo.get_state(PHONE)["bk"]["rooms"] == 0 and _plan(w) is None
    assert "Please share your name and mobile number to proceed." in w.wa.texts(PHONE)
    texts_before = len(w.wa.texts(PHONE))
    assert any(x.startswith("For 3 persons, 2 rooms are needed (2 per room). Or 3 persons can stay in 1 room(s)")
               for x in w.wa.texts(PHONE))  # 3 people -> 2 rooms, and 1 room (3 adults) is offered before photos


def test_too_few_rooms_asked_says_the_minimum(live):
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people, 2 rooms")
    texts = w.wa.texts(PHONE)
    # never a dead end (live chat 2026-11-20): the minimum is said, and 3 rooms are checked at once
    assert "Max 3 persons per room, so 8 persons need at least 3 rooms." in texts
    assert "Yes, rooms are available for your dates." in texts
    assert texts[-1] == "Do you need an extra bed?"  # 3 + 3 + 2: two rooms hold 3 adults, asked once
    assert not any("not available" in x for x in texts)
    assert _plan(w) == [("Standard", 2, 0), ("2", 1, 0)]
    chat(w, "Ok")  # 'Ok' never brings back the location question
    assert not any("Kindly confirm the Location" in x for x in w.wa.texts(PHONE)[len(texts):])


def test_form_with_bare_checkout_day_and_ok_never_asks_location_again(live):
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Room indo avde", "Alleppey")
    n = len(w.wa.texts(PHONE))
    chat(w, "Please share these details:\n\nCheck in :dec 29\nCheck out :30\nNumber of persons :3\nNumber of rooms:1")
    new = w.wa.texts(PHONE)[n:]
    assert not any(x.startswith("Please share these details") for x in new)  # 'Check out :30' = 30 Dec
    assert any("rooms are available" in x.lower() or "rooms available" in x.lower() for x in new)
    m = len(w.wa.texts(PHONE))
    chat(w, "Ok")
    assert not any("Kindly confirm the Location" in x for x in w.wa.texts(PHONE)[m:])


def test_an_old_unpaid_enquiry_never_gets_a_reminder_after_a_new_booking(live):
    """Live chat 2026-11-19: Demo Guest left a 23-25 Dec enquiry unpaid, booked and paid 25-27 Dec, then got 'Your payment
    link is still open for 4 more minutes'. A new booking closes the old enquiry and its link."""
    from datetime import timedelta
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 23 to dec 25, 1 person")
    chat(w, "Demo Guest 9000000002")
    old = w.repo.list_bookings(phone=PHONE)[0]
    assert old.status == "hold"
    chat(w, "restart", "Rooms", "Alleppey", "dec 25 to dec 27, 2 people")
    chat(w, "Demo Guest 9000000002")
    new = next(b for b in w.repo.list_bookings(phone=PHONE) if b.id != old.id)
    assert w.repo.get_booking(old.id).status == "expired"  # closed when the new enquiry was made
    assert old.payment_link_id in w.bot.payments.cancelled  # its link can no longer be paid
    w.bot.mark_paid(booking_id=new.id)
    sent = len(w.wa.texts(PHONE))
    w.clock.advance(minutes=w.bot.config.hold_minutes - 3)  # the old hold would have been 'about to expire'
    w.bot.sweep()
    assert w.wa.texts(PHONE)[sent:] == []  # no 'still open' message after the confirmation


def test_a_big_group_not_fitting_2_per_room_is_offered_3_per_room_then_ok_books(live):
    """Live chat 2026-11-19: 15 people on 25-27 Dec got only 'not available'. 6 rooms x 2 = 12 < 15, but 5 rooms at 3 per
    room fit: the bot offers that, and 'ok' goes ahead."""
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "Check in :dec 25\nCheck out :dec 27\nNumber of persons :15")
    assert transcript(w)[-1] == "BOT: 15 persons fit in 5 rooms (up to 3 per room). Shall I go ahead with 5 rooms?"
    chat(w, "ok")
    lines = transcript(w)
    assert "BOT: Yes, rooms are available for your dates." in lines
    assert "BOT: For 15 persons: 5 room(s)." in lines and lines[-1] == "BOT: Do you need an extra bed?"  # 3 in every room


def test_not_available_suggests_the_nearest_free_dates(live):
    w = live
    _live_setup(w)
    for key in ("Standard", "2", "Basic"):
        full(w, key, "2026-12-12", "2026-12-14")  # everything is booked on 12-14 Dec
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    assert transcript(w)[-1] == "BOT: Sorry, rooms are not available for your dates. Rooms are free on 10 Dec - 12 Dec or 14 Dec - 16 Dec."
    chat(w, "14 dec to 16 dec")
    assert "BOT: Yes, rooms are available for your dates." in transcript(w)  # the persons are kept


def test_a_lone_date_after_check_out_is_asked_is_the_check_out_and_nudges_get_a_reply(live):
    """Live chat 2026-11-19: 'For 29th Nov.?' -> 'Check out :' -> '30th Nov' got no reply; 'Please respond' too."""
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "3 Ppl")
    chat(w, "For 29th Nov.?")
    assert transcript(w)[-1] == "BOT: Please share these details:"
    chat(w, "30th Nov")
    assert "BOT: Yes, rooms are available for your dates." in transcript(w)
    n = len(w.wa.texts(PHONE))
    chat(w, "Please respond")
    assert len(w.wa.texts(PHONE)) > n


# ------------------------------------------------- answer like an agent (owner, 2026-11-20)
from app.providers.llm import MockLLM  # noqa: E402


def _ai_says(w, *lines):
    llm = w.bot._llm()
    llm.script[:0] = [MockLLM.text(x) for x in lines]


def test_a_question_with_a_room_request_is_answered_then_the_location_is_asked(live):
    w = live
    _ai_says(w, "Yes, every room has a sea view.")
    chat(w, "Do you have rooms with a sea view?")
    lines = transcript(w)
    assert lines[-2:] == ["BOT: Yes, every room has a sea view.", "BOT: Sure, Kindly confirm the Location 📍"]


def test_details_and_a_question_in_one_message_both_get_an_answer(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    _ai_says(w, "Yes, parking is free for guests.")
    chat(w, "25 dec to 27 dec, 2 people, is parking free?")
    lines = transcript(w)
    i = lines.index("BOT: Yes, parking is free for guests.")
    assert "BOT: Yes, rooms are available for your dates." in lines[i:]  # the answer first, then the room check


def test_the_ai_never_states_room_facts_beside_the_fixed_steps(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    _ai_says(w, "Rooms are available and the room fits 3 people. The pool is open 7 am to 7 pm.")
    chat(w, "25 dec to 27 dec, 3 ppl, pool timing?")
    lines = transcript(w)
    assert "BOT: The pool is open 7 am to 7 pm." in lines
    assert not any("fits 3" in x for x in lines)


def test_plain_details_never_call_the_ai(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    calls = len(w.bot._llm().calls)
    chat(w, "25 Dec\n3 ppl", "26 Dec")
    assert len(w.bot._llm().calls) == calls  # pure booking details are handled in code, fast and exact
    assert "BOT: Yes, rooms are available for your dates." in transcript(w)


def test_a_question_nothing_fixed_fits_gets_an_ai_answer_not_type_again(live):
    w = live
    _ai_says(w, "[no reply]", "Alleppey beach is 2 minutes walk from the resort.")
    chat(w, "how far is the beach?")
    assert transcript(w)[-1] == "BOT: Alleppey beach is 2 minutes walk from the resort."


def test_two_rooms_photos_each_start_with_the_room_number_and_name(live):
    # owner, 2026-11-20: between two rooms' photos a text says which room and number they are
    w = live
    _live_setup(w)
    rt = w.repo.get_room_type(w.rooms["Standard"].id)
    own = {n: [ph.save_photo(PNG + b"num" + n.encode() + bytes([i])) for i in range(2)] for n in rt.room_list}
    w.repo.save_room_type(RoomType(**{**rt.__dict__, "photo_urls": [], "number_photos": own}))
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 4 people")
    sent = [(k, p) for _, k, p in w.wa.to(PHONE)]
    label_108 = sent.index(("text", f"*Room 108 - {rt.name}*"))
    label_109 = sent.index(("text", f"*Room 109 - {rt.name}*"))
    assert [k for k, _ in sent[label_108 + 1:label_109]] == ["image", "image"]  # 108's photos between the labels
    assert [k for k, _ in sent[label_109 + 1:label_109 + 3]] == ["image", "image"]


def test_yes_to_the_bots_own_question_is_never_silent(live):
    # live chat 2026-11-20: 'Shall I book 3 rooms?' -> 'Yes' -> 'Ok' got nothing
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 8 people")
    w.bot.flow._text(PHONE, "8 guests need 3 rooms. Shall I book 3 rooms?") if hasattr(w.bot, "flow") else \
        w.bot._text(PHONE, "8 guests need 3 rooms. Shall I book 3 rooms?")
    n = len(w.wa.to(PHONE))
    chat(w, "Yes")
    assert len(w.wa.to(PHONE)) > n  # something always goes back


def test_room_counts_always_come_from_the_code_never_the_ai(live):
    # live chat 2026-11-20: 6 people, then '7 ppl', then 'how many rooms' -> the AI said '2 rooms with 1 extra bed
    # in each' (only 6 fit) and 'Let me check ... One moment'. Room maths is the code's, for every number of persons.
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14", "6 people")
    assert "For 6 persons, 3 rooms are needed (2 per room). Or 6 persons can stay in 2 room(s), up to 3 per room." \
        in w.wa.texts(PHONE)
    chat(w, "7 ppl")
    seven = "For 7 persons, 4 rooms are needed (2 per room). Or 7 persons can stay in 3 room(s), up to 3 per room."
    assert seven in w.wa.texts(PHONE)  # the new number of persons gets the code's sentence too
    n = len(w.wa.texts(PHONE))
    bad = "For 7 people, you need 4 rooms. Or you can take 2 rooms with 1 extra bed in each. One moment."
    w.llm.script[:0] = [MockLLM.text(bad)] * 3
    chat(w, "how many rooms")
    new = w.wa.texts(PHONE)[n:]
    assert not any("2 rooms with 1 extra bed" in x or "One moment" in x for x in new)
    assert any(seven in x for x in new)  # the AI's maths is replaced by the code's sentence


def test_a_group_bigger_than_the_free_rooms_is_told_what_is_free(live):
    # no fixed guest limit (owner, 2026-11-20): the real vacancy decides, and the guest is told what IS free
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14")
    n = len(w.wa.texts(PHONE))
    chat(w, "60 people")
    new = w.wa.texts(PHONE)[n:]
    assert any("enough for up to" in x and "60" in x for x in new), new


def test_a_long_stay_has_no_night_limit(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    n = len(w.wa.texts(PHONE))
    chat(w, "dec 12 to jan 25, 2 people")  # 44 nights
    assert "Yes, rooms are available for your dates." in w.wa.texts(PHONE)[n:]


def test_after_a_long_gap_the_guest_decides_new_or_continued_conversation(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    rows = w.repo.list_chat(PHONE, limit=50)
    assert w.bot._session_start(rows) == 0
    w.clock.advance(hours=50)
    chat(w, "ok what was the price")  # continues: the earlier chat is still the same conversation
    rows = w.repo.list_chat(PHONE, limit=50)
    assert w.bot._session_start(rows) == 0
    w.clock.advance(hours=50)
    chat(w, "Hi")  # a greeting after a long gap starts afresh
    rows = w.repo.list_chat(PHONE, limit=50)
    assert w.bot._session_start(rows) > 0


def test_photos_before_dates_show_every_room_and_say_why_dates_are_needed(live):
    # owner, 2026-11-21: photos are not restricted before the dates; the guest is told the dates are needed to check
    # which rooms are available, and is never told 'no other room is free on your dates' when they gave no dates
    w = live
    _live_setup(w)
    chat(w, "Hi", "Alleppey", "photos")
    assert "To check which rooms are available, we need your check-in and check-out dates." in w.wa.texts(PHONE)
    chat(w, "more photos", "other room photos", "send all photos")
    shown = {x for x in transcript(w) if x.startswith("PHOTO")}
    assert {"PHOTO:Standard", "PHOTO:2", "PHOTO:Basic", "PHOTO:general"} <= shown
    assert not any("no other room is free" in x for x in w.wa.texts(PHONE))
    assert w.wa.texts(PHONE).count("To check which rooms are available, we need your check-in and check-out dates.") == 1


def test_live_chat_2026_11_21_past_date_price_and_oky(live):
    # 'nov 20' typed at 12:50 am on 21 Nov was quietly read as 2027, then 'Price etreya' got the dates asked again
    from app.core.clock import IST as _IST
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    w.clock.set(datetime(2026, 11, 21, 0, 50, tzinfo=_IST))
    _live_setup(w)
    chat(w, "Hi", "Allepey", "Check in :nov 20\nCheck out :30\nNumber of persons :5\nNumber of rooms:2")
    assert w.wa.texts(PHONE)[-1] == "20 Nov has already passed. Please send your check-in and check-out dates again."
    chat(w, "Check in :nov 22\nCheck out :30\nNumber of persons :5\nNumber of rooms:2")
    assert "For 5 persons: 2 room(s)." in w.wa.texts(PHONE) and "Do you need an extra bed?" in w.wa.texts(PHONE)
    n = len(w.wa.texts(PHONE))
    chat(w, "Price etreya")  # 2 rooms x ₹3,000 x 8 nights: no extra bed unless the guest says yes
    assert w.wa.texts(PHONE)[n:] == ["Beach View Standard Rooms at First Floor: ₹3,000 per room per night.\n"
                                     "2 room(s), Beach View Standard Rooms at First Floor, "
                                     "22 Nov to 30 Nov 2026 (8 nights): total ₹48,000.",
                                     "Please share your name and mobile number to proceed."]  # the question went once
    chat(w, "Oky")  # any spelling of ok goes on to the open step (a short pointer: the ask is just above)
    assert w.wa.texts(PHONE)[-1] == "Please send your name and mobile number here to go ahead with the booking."


def test_the_rooms_sentence_always_follows_a_room_check(live):
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14", "4 people")
    assert "For 4 persons: 2 room(s)." in w.wa.texts(PHONE)


def test_the_location_question_is_always_the_owners_exact_message(live):
    # live chat 2026-11-21: 'Rooms needed' got the AI's own 'Sure, I can help with that. Kindly confirm the Location -
    # Alleppey or Kanthalloor?'. Whoever handles the message, the guest sees the owner's fixed wording.
    w = live
    _live_setup(w)
    exact = "Sure, Kindly confirm the Location 📍\nAlleppey or Kanthalloor ?"
    chat(w, "Rooms needed")
    assert w.wa.texts(PHONE)[-1] == exact
    chat(w, "restart")
    w.llm.script[:0] = [MockLLM.text("Sure, I can help with that. Kindly confirm the Location - Alleppey or "
                                     "Kanthalloor?")] * 3
    chat(w, "I am planning a trip with family next month, can you help me")
    assert w.wa.texts(PHONE)[-1] == exact
    assert not any("I can help with that" in x for x in w.wa.texts(PHONE))


def test_live_chat_2026_11_21_rooms_change_and_every_ok_answered(live):
    # 'റൂംസ് ഒരു 2 റൂം മതി' in a voice note was not read; '2 rooms mathi' got the AI's 'Appol booking details ready
    # aakkam' and then 'Ok' got silence. Every message must get an answer, and room counts come from the code.
    from app.core.clock import IST as _IST
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    w.clock.set(datetime(2026, 11, 21, 13, 3, tzinfo=_IST))
    _live_setup(w)
    w.llm.script[:0] = [MockLLM.text("Appol booking details ready aakkam.")] * 3
    chat(w, "Rooms needed", "ആ, അലപ്പിയിലാ നോക്കുന്നത്, അലപ്പി.",
         "ആ ഞാൻ ജനുവരി 1 മുതൽ ജനുവരി 4 വരെ ഉണ്ടാവും, പിന്നെ നമ്മൾ 5 പേരാണ് ഉള്ളത്, പിന്നെ റൂംസ് ഒരു 2 റൂം മതി.")
    assert "5 perkku 2 room." in w.wa.texts(PHONE) and "Extra bed venamo?" in w.wa.texts(PHONE)
    for text in ("Ok", "3 rooms mathi", "Ok", "2 rooms mathi", "Ok", "Ok"):
        n = len(w.wa.texts(PHONE))
        chat(w, text)
        assert len(w.wa.texts(PHONE)) > n, f"silence after {text!r}"
    assert not any("ready aakkam" in x for x in w.wa.texts(PHONE))
    assert w.wa.texts(PHONE).count("5 perkku 2 room.") == 2


def test_photos_only_when_the_guest_asks_for_them(live):
    # live chat 2026-11-21: 'I wanted a room ... send the details' (voice) got room photos and nothing else
    w = live
    _live_setup(w)
    w.llm.script[:0] = [MockLLM.tool("send_photos", place="Alleppey"), MockLLM.text("[no reply]")]
    before = transcript(w)
    chat(w, "ആ എനിക്കൊരു റൂം വേണമായിരുന്നല്ലോ. എവിടെയാണ് ഇതിങ്ങനെ ഇലക്ട്രിക്സിനും കാര്യങ്ങളൊക്കെ വരുന്നത്? "
            "ഡീറ്റെയിൽസും കാര്യങ്ങളൊക്കെ ഒന്ന് വിടാട്ടോ.")
    new = transcript(w)[len(before):]
    assert not any(x.startswith("PHOTO") for x in new), new
    assert "BOT: Sure, Kindly confirm the Location 📍" in new


def test_live_chat_2026_11_21_afternoon(live):
    # 'ok' got 'details ellam automatically vannittund'; 'room book chey' got the AI's own dates question; the
    # voice '5 പേരുണ്ടാവും' was not read as persons
    w = live
    _live_setup(w)
    w.llm.script[:0] = [MockLLM.text("Okay, details ellam automatically vannittund.")] * 2
    chat(w, "Rooms", "Alleppey", "ok")
    assert not any("automatic" in x for x in w.wa.texts(PHONE))
    _live_setup(w)
    w.llm.script[:0] = [MockLLM.text("Booking-inu check-in, check-out dates-um ethra per undennum ariyanam. "
                                     "Details onnu parayamo?")] * 4
    chat(w, "restart", "room book chey")
    assert w.wa.texts(PHONE)[-1] == "Sure, Kindly confirm the Location 📍\nAlleppey or Kanthalloor ?"
    chat(w, "Alleppey", "ok")
    assert not any("ariyanam" in x or "parayamo" in x for x in w.wa.texts(PHONE))
    chat(w, "നമ്മൾ ജനുവരി 1 മുതൽ ജനുവരി 3 വരെ ഉണ്ടാവും. നമ്മൾ 5 പേരുണ്ടാവും. പിന്നെ 2 റൂം മതി. ഓക്കേ.")
    assert "5 perkku 2 room." in w.wa.texts(PHONE) or \
        any(x.startswith("For 5 persons") or x.startswith("5 perkku") for x in w.wa.texts(PHONE))
    assert not any(x.startswith("Please share these details:\n\nNumber of adults") for x in w.wa.texts(PHONE))


def test_add_a_room_after_a_paid_booking_uses_the_same_dates(live):
    # live chat 2026-11-21: 'ok add 1 room also' then 'same date' got the full form again and again
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people", "Faris 9847012345")
    w.bot.mark_paid(booking_id=w.repo.list_bookings(phone=PHONE)[0].id)
    chat(w, "ok add 1 room also")
    assert w.wa.texts(PHONE)[-1] == "Please share these details:\n\nNumber of adults (above 6 years) :"  # dates, resort known
    n = len(w.wa.texts(PHONE))
    chat(w, "same date")
    assert len(w.wa.texts(PHONE)) > n  # never silent
    chat(w, "3")
    assert "Yes, rooms are available for your dates." in w.wa.texts(PHONE)[n:]
    assert w.repo.get_state(PHONE)["bk"]["check_in"] == "2026-12-12"


def test_a_name_correction_after_the_summary_changes_only_the_name(live):
    # live chat 2026-11-21: 'my name is not Test Guest, it is Demo Guest' (voice) started the booking again (dates form)
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people", "Test Guest 9847012345")
    w.llm.script[:0] = [MockLLM.tool("change_name", name="Demo Guest"), MockLLM.text("[no reply]")]
    n = len(w.wa.texts(PHONE))
    chat(w, "ആ ചെറിയൊരു കറക്ഷൻ ഉണ്ട് കേട്ടോ. എൻ്റെ പേര് നസീം അല്ല, എൻ്റെ പേര് ഷിബിൽ.")
    assert w.wa.texts(PHONE)[n:] == ["Sheri, peru Demo Guest ennu maatti."]
    assert [b.guest_name for b in w.repo.list_bookings(phone=PHONE)] == ["Demo Guest"]
    w.llm.script[:0] = [MockLLM.text("Please share your check-in and check-out dates.")] * 2
    n = len(w.wa.texts(PHONE))
    chat(w, "Already sent")
    new = w.wa.texts(PHONE)[n:]
    assert len(new) == 1 and "payment link" in new[0].lower() and "Check in" not in new[0]


def test_a_change_before_payment_gives_a_new_summary_and_link(live):
    # owner, 2026-11-21: the link is out but not paid; 'add 1 room' / '1 room venda' / '6 per' change the enquiry and a
    # NEW summary and payment link go at once. Dates, name and mobile are never asked again.
    w = live
    w.repo.save_property(Property(**{**w.repo.get_property(w.prop.id).__dict__, "extra_bed_rate": 500}))
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 4 people", "Demo Guest 9847012345")
    old_link = w.repo.list_bookings(phone=PHONE)[0].payment_link_url
    for text, rooms in (("add 1 room also", 3), ("1 room venda", 2), ("6 per aayi", 2)):
        n = len(w.wa.texts(PHONE))
        chat(w, text)
        new = w.wa.texts(PHONE)[n:]
        held = [b for b in w.repo.list_bookings(phone=PHONE) if b.status == "hold"]
        assert sum(b.rooms for b in held) == rooms, (text, held)
        assert any(x.startswith("Following are the glimpse of your enquiry") and "Demo Guest" in x for x in new), new
        assert any("payments.example/mock/" in x for x in new) and not any("Check in :" in x or "name and mobile" in x for x in new)
    assert all(b.payment_link_url != old_link for b in w.repo.list_bookings(phone=PHONE) if b.status == "hold")


def test_a_message_sent_while_photos_go_waits_its_turn(live):
    # live chat 2026-11-21: '4 people, make it one room' sent while the first answer's photos were going: the photos
    # were cut off, a room label went twice and the name ask never came
    import threading
    import time as _time

    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey")
    slow = w.wa.send_image

    def send_image(*a, **k):
        _time.sleep(0.02)
        return slow(*a, **k)

    w.wa.send_image = send_image
    first = threading.Thread(target=chat, args=(w, "jan 10 to jan 13, 3 people, 2 rooms"))
    first.start()
    _time.sleep(0.1)  # the photos of the first answer are going now
    chat(w, "sorry 4 people, make it one room")
    first.join()
    texts = w.wa.texts(PHONE)
    labels = [x for x in texts if x.startswith("*Room ")]
    assert len(labels) == len(set(labels)), labels  # no room label twice
    assert texts[-1] in ("Please share your name and mobile number to proceed.",
                         "Please send your name and mobile number here to go ahead with the booking.") or \
        any("name and mobile" in x for x in texts[-3:]), texts[-4:]
    assert "For 4 persons: 2 room(s)." in texts


def test_an_answer_without_a_place_to_the_location_question_gets_the_short_re_ask(live):
    # live chat 2026-11-21: 'Yeah, I want a deluxe.' (voice) to the location question got silence
    w = live
    for ai in (None, "Which location would you like, Alleppey or Kanthalloor?"):
        _live_setup(w)
        chat(w, "restart", "Hello brother, I need a room there.")
        if ai:
            w.llm.script[:0] = [MockLLM.text(ai)] * 3
        n = len(w.wa.texts(PHONE))
        chat(w, "Yeah, I want a deluxe.")
        assert w.wa.texts(PHONE)[n:] == ["Alleppey or Kanthalloor ?"], (ai, w.wa.texts(PHONE)[n:])


def test_a_lower_price_ask_first_gets_the_value_then_the_owner(live):
    # owner, 2026-11-21: the first ask gets a short reason it is worth it (no owner numbers, no payment-link reminder,
    # no 'I wish I could help'); only when they ask again, the owner's numbers
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "dec 12 to dec 14, 2 people")
    w.llm.script[:0] = [MockLLM.text(
        "I hear you, and I wish I could help. The value here is really in the direct beach access and the sea-view AC "
        "rooms. If you would like, the owner can speak with you directly at 9497861924. Your payment link is still "
        "active if you would like to go ahead.")] * 2
    n = len(w.wa.texts(PHONE))
    chat(w, "can you reduce the price?")
    assert w.wa.texts(PHONE)[n:] == ["The value here is really in the direct beach access and the sea-view AC rooms."]
    w.llm.script[:0] = [MockLLM.text("The beach access and the sea view make it worth it.")] * 2
    n = len(w.wa.texts(PHONE))
    chat(w, "please give some discount")
    new = w.wa.texts(PHONE)[n:]
    assert len(new) == 1 and "owner can speak with you directly" in new[0]


def test_restart_starts_the_language_fresh(live):
    # live chat 2026-11-21: after Malayalam voice notes, 'restart' then 'yes' got 'Yes, sir. Enthu help cheyyam?'
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "jan 1 muthal 3 vare 2 per")
    assert w.repo.get_state(PHONE).get("style") == "manglish"
    chat(w, "restart")
    st = w.repo.get_state(PHONE)
    assert st.get("lang", "en") == "en" and st.get("style") in (None, "en")


def test_the_booked_date_after_payment_is_talk_about_that_booking(live):
    # live chat 2026-11-22: after the confirmation 'Lets meet on 21jan' got the form for a new booking
    w = live
    _live_setup(w)
    chat(w, "Rooms", "Alleppey", "jan 21 to jan 23, 3 people, 1 room", "Faris 9847012345")
    w.bot.mark_paid(booking_id=w.repo.list_bookings(phone=PHONE)[0].id)
    w.llm.script[:0] = [MockLLM.text("See you on 21 Jan!")] * 2
    n = len(w.wa.texts(PHONE))
    chat(w, "Lets meet on 21jan")
    new = w.wa.texts(PHONE)[n:]
    assert new == ["See you on 21 Jan!"], new

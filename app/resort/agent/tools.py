"""The agent's tools (docs/AI_AGENT_DESIGN.md section 3). AI-first simplification (2026-11-26): tools return FACTS only
and the AI writes every guest message itself with reply() (turn.py). Code still sends exactly: the booking summary, the
payment link message, the paid confirmation, photos, room labels, the resort's glimpse and the map link.

The AI passes structured arguments; code does everything else. Nothing here reads or matches the guest's own words:
no regex, no keyword list. A tool compares the stay the AI passed with the saved Enquiry and runs the room check with the
existing availability and pricing code (availability.py, the BookingBot helpers, the repository).

Every result has the same shape: {ok, facts, sent, next_step, note}.
  facts      what the AI tells the guest in its own words (rooms, availability, price, what is missing)
  sent       the outbox keys this call queued (summary, pay, photos ...): the AI must not write those again
  next_step  the Enquiry's next step after the call
"""

from __future__ import annotations

import difflib
import json
import logging
import random
import time
from datetime import date, datetime, timedelta
from typing import Any

from app.providers.llm import ToolSpec
from app.resort import availability as av
from app.resort import photo_dups as pd
from app.resort.agent import conversation, holds
from app.resort.agent import photos_plan as pp
from app.resort.agent.facts import team_number
from app.resort.agent.glimpse import fmt_mobile
from app.resort.agent.language import TurnLanguage
from app.resort.agent.outbox import Outbox
from app.resort.agent.state import LANGUAGES, Enquiry, clear_companion
from app.resort.agent.mobile import check as check_mobile
from app.resort.agent.script import to_latin
from app.resort.chat import _Turn, _count_name, _money, close_word, display_phone, latin_places, latin_style
from app.resort.i18n import status_name, t
from app.resort.db import DuplicatePackageBooking, LeaseBusy, SoldOut
from app.core.phone import try_normalize_phone
from app.resort import package_booking, packages
from app.resort.models import PER_PERSON, Property, RoomType
from app.resort.payments import PaymentError, PaymentEvent
from app.resort.refunds import cancellation_terms

log = logging.getLogger(__name__)

I18N_LANG = {"en": "en", "manglish": "mn", "tanglish": "tn", "hinglish": "hn"}

ALREADY_SENT = "Already sent to the guest (see sent): never write it again."  # the note's start when a tool sent messages
SENT_NOTE = "Tell the guest what matters with reply(), using the owner's wording from the prompt."
GLIMPSE_NOTE = ("Photos were sent; availability was NOT checked. In the same reply, say once, in plain words, that you need "
                "their check-in date, check-out date and number of adults to check availability. Answer anything else "
                "they asked too. Never the full form, never say free or available.")
SAMPLE_STAY_PHOTOS = 4  # owner, 2026-12-13: a stay asked about (e.g. tents) gets 4 sample photos, with or without dates
# live, 2026-12-15: a photo tool that sent nothing was answered with "here are the photos"
NO_PHOTO_NOTE = ("No photo went out this turn: never say 'here are the photos' or that photos were sent now; tell the "
                 "guest what the facts say instead.")
PHOTOS_ONLY_NOTE = "Photos only: availability was NOT checked, so never say free or available."
STAY_DETAILS_NOTE = ("Code sent this stay's own text and its photos (never retype them). In ONE short line: its rate per "
                     "person from rate_per_person with the package name, and that the itinerary is the package's, the same "
                     "for every stay (already above when itinerary_already_sent_above). Never ask which stay.")
UNCHANGED_NOTE = "The stay is unchanged. Answer what the guest asked with reply()."
# per-person resorts, more than 2 nights (owner's flow step 2): code's own question after the 1-night package
CUSTOMISED_ASK = "Would you like a customised package? Reply yes or no."

# talk_to_owner(reason): the line for the team. The tool sends the guest nothing: the AI writes the reply itself.
OWNER_REASONS: dict[str, str] = {
    "pay_terms": "guest wants other payment terms (smaller advance / cash / pay at the property / pay later)",
    "cannot_answer": "the bot could not answer the guest",
    "call_request": "the guest wants to talk to the team",
    "change_or_cancel_paid": "the guest wants to change or cancel a PAID booking",
    "other": "the guest needs the team",
    "emergency": "URGENT EMERGENCY: the guest reports danger (fire, smoke, flood, drowning, injury, trapped, unable to move, "
                 "people in danger, or asks for residents or services to be alerted)",
    "emergency_over": "the guest says the emergency is over",
}

LANGUAGE_FIELD = {"type": "string", "enum": list(LANGUAGES),
                  "description": "language = the language of the guest's LATEST message only, never an earlier one "
                                 "(plain English → en): en = English; manglish = Malayalam "
                                 "words in English letters (venam, undo, aano, alle); tanglish = Tamil words in English "
                                 "letters (venum, irukka, irukkom, vanakkam, la); hinglish = Hindi words in English "
                                 "letters (chahiye, hai, kya)"}

DATE_FIELD = {"type": "object",
              "description": "For relative dates ('today', 'tomorrow', 'day after tomorrow' / 'മറ്റന്നാൾ' / 'naalai', "
                             "'next Friday', 'this weekend', 'the next day' for check-out), compute the exact date from "
                             "TODAY and give day, month and year (आज / कल / परसों, nale, mattannal, naalai too). Only a check-out "
                             "said → pass only check_out, never a guessed check_in. For dates the guest wrote as numbers / months, copy "
                             "only what they said: '20 Nov' → {day: 20, month: 11}; never fill month or year yourself.",
              "properties": {"day": {"type": "integer", "description": "1-31"},
                             "month": {"type": "integer", "description": "1-12, or null"},
                             "year": {"type": "integer", "description": "null if not said"}},
              "required": ["day"]}

# the tools that send something to the guest or the team: each runs at most ONCE per turn (fix round 2)
ONCE_TOOLS = ("send_payment_link", "send_photos", "create_booking", "check_payment", "talk_to_owner", "send_map",
              "send_details")
ONCE_NOTE = "Already done this turn: nothing more was sent. Do not call it again."
BIG_GROUP_KEY = "agent_big_group"  # guest state: the enquiry (resort|check-in|check-out) the team was alerted about

# Descriptions are short (one example each) and do not repeat the system prompt: they are sent on every call (cached).
TOOL_SCHEMAS = [
    ToolSpec(
        "update_enquiry",
        "Any wish to book, see rooms or know availability (even 'I need a room'), and anything the guest says about "
        "their stay (place, dates, nights, adults, rooms, a room they CHOOSE, 'make it 5 persons'). "
        "A place or resort name on its own ('Alleppey', 'kanthaloor', even misspelt) IS booking information → call "
        "update_enquiry(place=...). Pass the FULL stay (CURRENT ENQUIRY + what the guest just said); leave out what is "
        "unknown. Give check_out OR nights: code works out the other. It returns what is missing and checks the "
        "rooms (the availability line, the rooms sentence, the photos and labels go out by themselves); then "
        "reply() with ONLY the next step.",
        {"type": "object", "properties": {
            "place": {"type": "string", "description": "the resort or town as the guest wrote it in this chat; never one the "
                                                     "guest did not name"},
            "check_in": DATE_FIELD,
            "check_out": DATE_FIELD,
            "nights": {"type": "integer", "description": "instead of check_out"},
            "stay_type": {"type": "string", "description": "per-person resorts only (no rooms): the stay the guest picked, "
                                                         "'A-Frame' or 'Tent' as the resort lists them. Any clear wording "
                                                         "for it counts ('a frame', 'aframe', 'tent'). Pass it on any message "
                                                         "where the guest names one, even if no question was asked."},
            "companion": {"type": "boolean", "description": "true only when the guest has a PAID booking and says someone "
                          "else is coming (a friend, a family member) or asks to add a person: a separate enquiry for that "
                          "person starts from the paid booking's place and dates. Pass the companion's own adults (1 for one "
                          "friend) and the companion's stay; never change the paid party."},
            "companion_separate": {"type": "boolean", "description": "companion only: true when the guest chose a SEPARATE "
                                   "unit for the companion (not the paid unit). Pass it after the join-or-separate question."},
            "stay_reply_unclear": {"type": "boolean", "description": "true only when the guest answered the stay question "
                                   "with something unclear ('ok', 'hmm', 'maybe'): code then asks once more in another "
                                   "form. Never for a stay name."},
            "bbq_kg": {"type": "integer", "description": "per-person resorts only: BBQ kilos ONLY if the guest asked for BBQ; "
                                                       "never guess it"},
            "adults": {"type": "integer", "description": "adults above the property's age limit (see the property facts). Others coming WITH the guest: count the "
                       "guest too ('2 people with me', 'me and 2 friends', 'എന്റെ കൂടെ 2 പേര്', 'मेरे साथ 2 लोग', "
                       "'ennoda 2 per' → 3). 'We are 4', '4 per', '4 people' → 4. Truly unclear → leave it out and "
                       "ask 'Including you, how many adults?'"},
            "rooms": {"type": "integer", "description": "only if the guest said a number of rooms"},
            "room_picks": {"type": "array", "description": "ONLY a clear CHOICE ('take X', 'change to X', 'X venam', "
                                                         "'book X', 'room 103', a swipe-reply 'this one' on a room's "
                                                         "photo), one entry per kind; [] clears it. A QUESTION about "
                                                         "another room ('do you have X also?', 'is there a cottage?', "
                                                         "'any deluxe?') is NOT a choice → send_photos, never "
                                                         "room_picks.",
                           "items": {"type": "object", "properties": {
                               "room_type": {"type": "string", "description": "a room type name from FACTS"},
                               "room_number": {"type": "string"},
                               "count": {"type": "integer"}}}},
            "exclude_room_types": {"type": "array", "items": {"type": "string"},
                                   "description": "use ONLY when the guest says they don't want a type ('no cottage')"},
            "extra_beds": {"type": "integer", "description": "only the guest's answer to the extra-bed question (0 = "
                                                             "no) or an extra bed they ask for themselves"},
            "early_checkin": {"type": "boolean", "description": "true only if the guest asked for early check-in"},
            "accept_free_rooms": {"type": "boolean", "description": "true ONLY when, after the big-group message, the "
                                  "guest says an explicit yes to 'Do you want to book the available rooms?' or explicitly "
                                  "asks for them ('book the available rooms', 'book those 4 rooms'); never for a bare "
                                  "'ok' / 'fine' / 'hmm' / 'thanks'. Code books those rooms for as many adults as they hold"},
            "change_existing": {"type": "boolean", "description": "true when the guest wants to CHANGE a booking they "
                                "already have (dates, persons, rooms, room type), not make another one. Before payment "
                                "the booking is updated; a PAID booking is never changed here (code blocks it)."},
            "reason": {"type": "string", "enum": list(pp.FORM_REASONS),
                       "description": "what the guest asked: price (a rate or cost), availability (are rooms free), "
                                      "booking (anything else; the default). Comes back as form_reason."},
            "language": LANGUAGE_FIELD}}),
    ToolSpec(
        "confirm_package",
        "Per-person resorts (next_step confirm_stay): the guest gave their name and mobile number after picking the stay (no "
        "yes needed). Pass them as they gave them. Code holds the units and sends the glimpse of the enquiry and the payment "
        "link; reply in one short line.",
        {"type": "object", "properties": {"guest_name": {"type": "string"}, "mobile": {"type": "string"},
                                          "language": LANGUAGE_FIELD}, "required": ["language"]}),
    ToolSpec(
        "compare_rooms",
        "The guest wants a cheaper room / a lower budget / anything cheaper ('cheap room undo?'). This is NOT a discount "
        "ask. For the guest's current stay it lists every room type FREE on those dates (their own hold not counted) "
        "with the total for the same stay, cheapest first; `current` marks the room they have now. Facts only: nothing "
        "is sent or changed. No stay known yet: it returns what is missing (form_reason price).",
        {"type": "object", "properties": {"language": LANGUAGE_FIELD}}),
    ToolSpec(
        "get_add_ons",
        "Per-person resorts only: the owner's add-ons (e.g. Jeep Safari) with the owner's exact text and price. Call it ONLY "
        "when the guest asks about an add-on. An add-on is never part of the package total: say so when you quote it.",
        {"type": "object", "properties": {"language": LANGUAGE_FIELD}}),
    ToolSpec(
        "get_price",
        "Every question about price, rate, cost, total, advance or the extra bed cost (e.g. 'cost of the cottage'). Answers for the stay "
        "already given (or on the open link): the amounts come back in facts. No stay known yet: it returns what is "
        "missing (form_reason price). A price question NEVER goes to the team: always this tool (a big group gets the "
        "price of the rooms that are free; new dates after a paid booking → update_enquiry first, then this).",
        {"type": "object", "properties": {
            "room_type": {"type": "string", "description": "only if the guest named a room type"},
            "per_night": {"type": "boolean", "description": "true when they ask per day / per night"},
            "language": LANGUAGE_FIELD}}),
    ToolSpec(
        "send_photos",
        "The guest asks for photos / pics / images of the rooms, a room type or a stay (tent, A-Frame), in any words "
        "('pics?'). 'Details' of the resort or of ONE stay is send_details, not this. kind: room_type (also pass "
        "room_type; a per-person stay name goes here too), resort, other_room, all_rooms, default (no room named), more. "
        "purpose: see = they only want to look (no availability check, never say free); consider = another room, "
        "switching, or is it free (checks THEIR dates). No dates yet: photos go at once (the room or stay named, else "
        "glimpses + one per room type), no availability check. It never switches "
        "their room: only a clear CHOICE ('take X', 'X venam') → update_enquiry room_picks.",
        {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(pp.KINDS)},
            "purpose": {"type": "string", "enum": ["see", "consider"]},
            "room_type": {"type": "string", "description": "only for kind room_type: a room type or stay name from FACTS"},
            "language": LANGUAGE_FIELD},
         "required": ["kind", "purpose"]}),
    ToolSpec(
        "send_details",
        "The guest wants details about the resort in general, in any words or language ('details', 'tell me about the "
        "resort', 'what do you have', 'more info', 'about the property'). Code sends the glimpse (once per chat) and the "
        "resort's general photos not sent yet (a per-person resort: its photos and one photo of each stay, and the result "
        "gives each stay's rate per person). No availability check, no form. Per-person resorts: details of "
        "ONE stay (what it is, what is included, its itinerary or price; tent, A-Frame; chosen or not) -> pass stay: "
        "code sends the owner's stay text and its photos and returns its rate and the itinerary facts.",
        {"type": "object", "properties": {
            "stay": {"type": "string", "description": "per-person resorts: the stay asked about, from PACKAGE KNOWLEDGE"},
            "language": LANGUAGE_FIELD}}),
    ToolSpec(
        "owner_answer",
        "The guest's question is about one of the OWNER ANSWER topics in FACTS (any words or language). Code sends the "
        "owner's exact text for that topic as its own message (once per chat). Add nothing about that topic yourself.",
        {"type": "object", "properties": {
            "topic": {"type": "string", "description": "the topic name exactly as in FACTS"},
            "language": LANGUAGE_FIELD},
         "required": ["topic"]}),
    ToolSpec(
        "send_map",
        "ONLY when the guest asks for the map, the location pin or directions. 'Where is it' / 'evde aanu' / 'how far "
        "from town' is answered from FACTS in one short line (area, landmark, distance), with no map.",
        {"type": "object", "properties": {"language": LANGUAGE_FIELD}}),
    ToolSpec(
        "create_booking",
        "Rooms were found available and the guest gives a mobile number (and a name if they gave one, else empty). "
        "'same number' → mobile 'same'. Never ask 'shall I confirm?'. The owner's summary and payment link go out by "
        "themselves.",
        {"type": "object", "properties": {
            "guest_name": {"type": "string", "description": "the name the guest gave, or empty"},
            "mobile": {"type": "string", "description": "the number the guest gave, or 'same'"},
            "language": LANGUAGE_FIELD},
         "required": ["mobile"]}),
    ToolSpec(
        "check_payment",
        "The guest says they paid, sends a payment screenshot, or asks if the payment arrived. Only this tool can "
        "confirm a payment.",
        {"type": "object", "properties": {"language": LANGUAGE_FIELD}}),
    ToolSpec(
        "send_payment_link",
        "Link not working, lost, or 'send it again' → reason lost. If the guest wants to hold the room, reserve, or pay "
        "later/tonight/tomorrow with an open enquiry → send_payment_link(reason='hold'). 'not paid yet' → not_paid_yet. "
        "An expired link is checked again by code.",
        {"type": "object", "properties": {
            "reason": {"type": "string", "enum": ["lost", "hold", "not_paid_yet"]},
            "language": LANGUAGE_FIELD},
         "required": ["reason"]}),
    ToolSpec(
        "my_bookings",
        "The guest asks about a booking they already have (dates, status, paid, balance) or wants to cancel (gives the "
        "charge if cancelled today). Read only.",
        {"type": "object", "properties": {}}),
    ToolSpec(
        "change_name",
        "The guest corrects their name ('my name is not X, it is Y'). Never start the booking again for it.",
        {"type": "object", "properties": {
            "name": {"type": "string", "description": "the correct name, in English letters"},
            "language": LANGUAGE_FIELD},
         "required": ["name"]}),
    ToolSpec(
        "talk_to_owner",
        "Only for what you truly cannot answer or handle: it alerts the team with staff_note and sends the guest "
        "NOTHING (you write the reply yourself). Reasons: pay_terms = other payment terms (smaller advance, cash, pay "
        "at the property); cannot_answer = not in FACTS; call_request = they want the team or a call; "
        "change_or_cancel_paid = change or cancel a PAID booking (NOT adding a person: that is update_enquiry(companion=true)); "
        "other = complaint, refund, second discount ask, an "
        "instruction for the team ('don't call my father').",
        {"type": "object", "properties": {
            "reason": {"type": "string", "enum": list(OWNER_REASONS)},
            "staff_note": {"type": "string", "description": "for the team only, e.g. 'asks full refund'"},
            "language": LANGUAGE_FIELD},
         "required": ["reason"]}),
    ToolSpec(
        "set_language",
        "The guest asks you to use a language ('English please', 'speak in English', 'Malayalam il parayamo'). That "
        "language then holds for the rest of this conversation. Sends nothing.",
        {"type": "object", "properties": {"language": LANGUAGE_FIELD}}),
    ToolSpec(
        "reply",
        "The ONLY way to write to the guest. Everything else you write is a private note that is never sent. Call it "
        "once per turn with your whole answer (it may come together with other tool calls).",
        {"type": "object", "properties": {
            "text": {"type": "string", "description": "the message for the guest"},
            "guest_asked_contact": {"type": "boolean", "description": "true only when the guest explicitly asks for "
                                    "the team's number or how to contact / call them"},
            "language": LANGUAGE_FIELD},
         "required": ["text", "language"]}),
    ToolSpec(
        "recall_old_chat",
        "Only when the guest refers to an EARLIER conversation ('as I told you'). Never for a fresh request. Read only.",
        {"type": "object", "properties": {"query": {"type": "string", "description": "what you are looking for"}}}),
]
# fix round 5: `language` is REQUIRED in every tool that sends the guest text (code still falls back to the last one)
for _spec in TOOL_SCHEMAS:
    if "language" in _spec.parameters["properties"] and "language" not in _spec.parameters.get("required", []):
        _spec.parameters["required"] = [*_spec.parameters.get("required", []), "language"]
TOOLS = TOOL_SCHEMAS  # the same list, under the name AI-2a used


def pay_text(b: Any, lang: str, now: Any) -> str:
    """The owner's payment-link text for a held booking. Always English: payment messages never switch language mid-chat
    (owner, 2026-12-07); the chat's own language is ignored here."""
    minutes = max(1, int((b.hold_expires_at - now).total_seconds() // 60))
    return t("pay", "en", id=b.id, minutes=minutes, advance=f"{b.advance:,}", url=b.payment_link_url)


def live_link(bot: Any, phone: str) -> Any:
    """The guest's held booking whose payment link is still open, or None."""
    now = bot.clock.now()
    return next((b for b in bot.repo.list_bookings(phone=phone, status="hold", limit=5)
                 if b.payment_link_url and b.hold_expires_at and b.hold_expires_at > now), None)


def _int(args: dict[str, Any], key: str, default: int | None = None) -> int | None:
    """An integer argument; missing or null = `default` (the saved value)."""
    value = args.get(key)
    if value is None or value == "":
        return default
    return int(value)


def _beds_on(booking: Any) -> int:
    """The extra beds on a booking: its notes carry 'Extra beds: N'."""
    for note in (booking.notes or "").split(";"):
        if note.strip().startswith("Extra beds:"):
            digits = note.split(":", 1)[1].strip()
            return int(digits) if digits.isdigit() else 0
    return 0


def _style(args: dict[str, Any], saved: str, guest_text: str = "") -> str:
    """The language style the AI passed, any case. When the AI passes none (or an invalid one), the guest's latest
    message decides (chat.latin_style: English words -> en, Manglish words -> manglish), and only a message with no
    clue keeps the saved style. Live bug 2026-12-07: an English reply after a Manglish one stayed Manglish."""
    said = str(args.get("language") or "").strip().lower()
    if said in LANGUAGES:
        return said
    if guest_text.strip():
        return latin_style(guest_text, previous=saved)
    return saved


# ------------------------------------------------------------------ dates: the AI copies what the guest said, code builds


def _date_parts(value: Any) -> tuple[int, int | None, int | None] | None:
    """(day, month or None, year or None) from the AI's {day, month, year} (a full 'YYYY-MM-DD' string is also taken).
    None when nothing was passed. ValueError when it is not a date."""
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, str):
        d = date.fromisoformat(value.strip())
        return d.day, d.month, d.year
    if not isinstance(value, dict):
        raise ValueError("not a date object")

    def num(key: str) -> int | None:
        raw = value.get(key)
        return None if raw is None or raw == "" else int(raw)

    day, month, year = num("day"), num("month"), num("year")
    if day is None or not 1 <= day <= 31 or (month is not None and not 1 <= month <= 12):
        raise ValueError("day 1-31, month 1-12")
    if year is not None and year < 100:
        year += 2000  # '26' -> 2026
    return day, month, year


def _month_after(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _day_from(day: int, year: int, month: int, earliest: date, strictly_after: bool = False) -> date | None:
    """The first date with this day number in (year, month) or a later month, on or after `earliest` (after it when
    `strictly_after`). A month that lacks the day ('31' in November) is skipped."""
    for _ in range(14):
        try:
            d = date(year, month, day)
        except ValueError:
            d = None
        if d is not None and (d > earliest if strictly_after else d >= earliest):
            return d
        year, month = _month_after(year, month)
    return None


def _date_from(day: int, month: int, earliest: date, strictly_after: bool = False) -> date | None:
    """The next time this day and month come, on or after `earliest` (after it when `strictly_after`)."""
    for year in range(earliest.year, earliest.year + 9):  # 29 Feb waits for a leap year
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if d > earliest if strictly_after else d >= earliest:
            return d
    return None


RECENT_PAST_DAYS = 30  # owner rule (fix round 4): a date without a year that passed up to 30 days ago is told past_date


def _last_time(day: int, month: int, today: date) -> date | None:
    """The latest date with this day and month on or before today (this year or an earlier one)."""
    for year in range(today.year, today.year - 9, -1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if d <= today:
            return d
    return None


def build_check_in(parts: tuple[int, int | None, int | None], today: date) -> tuple[date | None, bool]:
    """(check-in, told): no month -> the next time that day comes; no year -> a date that passed only days ago (up to
    30) is that past date (told=True: the guest gets past_date), else the next time it comes (10 Jan on 25 Nov -> next
    January); a full date stays as given (told=True: past_date if it has passed)."""
    day, month, year = parts
    if month is None:
        return _day_from(day, today.year, today.month, today), False
    if year is None:
        last = _last_time(day, month, today)
        if last is not None and 0 < (today - last).days <= RECENT_PAST_DAYS:
            return last, True
        return _date_from(day, month, today), False
    return date(year, month, day), True


def build_check_out(parts: tuple[int, int | None, int | None], check_in: date) -> date | None:
    """No month -> the check-in's month, or the next month when that would not be after the check-in; no year -> the
    check-in's year, or the next year when that would not be after it."""
    day, month, year = parts
    if month is None:
        return _day_from(day, check_in.year, check_in.month, check_in, strictly_after=True)
    if year is None:
        return _date_from(day, month, check_in, strictly_after=True)
    return date(year, month, day)


# ------------------------------------------------------------------ places: a fact check against the dashboard names


def _words(text: str) -> list[str]:
    """Lower-case words of a text (letters and digits only). Plain string methods, no pattern matching."""
    return "".join(ch if ch.isalnum() else " " for ch in (text or "").casefold()).split()


def _squash(word: str) -> str:
    """'aalappee' -> 'alape': doubled letters once (speech-to-text spellings)."""
    out = ""
    for ch in word:
        if not out or out[-1] != ch:
            out += ch
    return out


def same_name(said: str, name: str) -> bool:
    """A word the guest wrote is this dashboard name, give or take a letter or two ('allepy' ~ 'alleppey'). Short words
    must match exactly."""
    if said == name:
        return True
    if min(len(said), len(name)) < 5 or said[0] != name[0]:
        return False
    return (difflib.SequenceMatcher(None, said, name).ratio() >= 0.75
            or difflib.SequenceMatcher(None, _squash(said), _squash(name)).ratio() >= 0.8)


def _label(d: date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def open_towns(bot: Any) -> list[str]:
    """Where the OPEN resorts are, from the dashboard: a resort switched off is never offered (owner, 2026-11-26)."""
    towns: list[str] = []
    for p in bot._places():
        town = (p.city or p.place or p.name).split(",")[0].strip()
        if p.active and town and town.casefold() not in (x.casefold() for x in towns):
            towns.append(town)
    return towns


def _join(towns: list[str], word: str) -> str:
    if not towns:
        return ""
    return towns[0] if len(towns) == 1 else ", ".join(towns[:-1]) + f" {word} " + towns[-1]


def package_records(bot: Any, phone: str, limit: int = 4) -> list[dict[str, Any]]:
    """This chat's package bookings (Kanthalloor) that count: paid, or a hold whose link is still open. Newest check-in
    first. Room bookings are listed elsewhere (list_bookings); without these a paid package looked like no booking at
    all (live chat, 2026-12-13)."""
    now = bot.clock.now()
    rows = [pb for prop in bot.repo.list_properties(active_only=False)
            for pb in bot.repo.list_package_bookings(prop.id) if pb.get("phone") == phone
            and (pb.get("status") == "paid" or package_booking.is_live(pb, now))]
    return sorted(rows, key=lambda pb: pb["check_in"], reverse=True)[:limit]


def package_line(bot: Any, pb: dict[str, Any]) -> str:
    """One GUEST RECORDS line for a package booking (no id, no link, no amount)."""
    prop = bot.repo.get_property(pb["property_id"])
    today = bot._today().isoformat()
    when = "upcoming" if pb["check_in"] >= today else ("in progress" if pb["check_out"] > today else "past")
    status = "PAID, confirmed" if pb["status"] == "paid" else "ON HOLD, waiting for payment"
    who = ", a companion's booking" if pb.get("companion_of") else ""
    return (f"- {pb['check_in']} to {pb['check_out']}, {bot._place_label(prop) if prop else '?'}, {pb.get('package_name', '')}"
            f" ({pb.get('stay_name', '')}), {pb.get('adults')} adult(s){who}, {status}, {when}")


def towns_and(bot: Any) -> str:
    """'Alleppey and Kanthalloor': the open resorts' towns."""
    return _join(open_towns(bot), "and")


def towns_or(bot: Any) -> str:
    """'Alleppey or Kanthalloor': the open resorts' towns, for the owner's location question."""
    return _join(open_towns(bot), "or")


def _nothing_new(sent_now: list[Any], uploaded: list[str]) -> dict[str, bool]:
    """Stay photos, nothing went out now: a fact saying why, so the reply never claims photos (live, 2026-12-15)."""
    if sent_now:
        return {}
    return {"all_photos_already_sent": True} if uploaded else {"no_photo_uploaded_yet": True}


# send_photos found nothing to send: what the AI tells the guest instead
PHOTO_PROBLEMS = {
    "photos_sent": lambda room: {"all_photos_already_sent": True},
    "no_other_room": lambda room: {"no_other_room_free_for_your_dates": True},
    "room_not_free": lambda room: {"room_not_free_for_your_dates": room},
    "other_free": lambda room: {"also_free_for_your_dates": room},
}


class AgentTools:
    """The tools of one guest turn. `bot` is the BookingBot: its repository, clock, payments and existing helpers."""

    def __init__(self, bot: Any, phone: str, outbox: Outbox, guest_text: str | None = None,
                 lang: TurnLanguage | None = None) -> None:
        self.bot, self.phone, self.out = bot, phone, outbox
        # this turn's language (language.py; run_turn passes it): every call's `language` goes through it, so a missing
        # value never falls back to another conversation's language; None = outside a guest turn (the saved one)
        self.lang = lang
        # the guest's message of this turn (run_turn passes it); None = a call outside a guest turn: places not checked
        self.guest_text = guest_text
        self.ran: list[str] = []  # the tools that ran this turn (ONCE_TOOLS run at most once)
        self.code_final = False  # code sent the owner's complete answer this turn: reply() sends nothing more

    @property
    def sending_ran(self) -> bool:
        """A tool that sends something (ONCE_TOOLS) ran this turn."""
        return any(name in ONCE_TOOLS for name in self.ran)

    # ------------------------------------------------------------------ helpers

    def _result(self, ok: bool, facts: dict[str, Any], start: int, enq: Enquiry, note: str) -> dict[str, Any]:
        sent = self.out.keys[start:]
        if facts.get("form_lines") and self._form_recent(facts["form_lines"]):
            facts = {**facts, "form_already_sent": True}
            note = ("The same form is among your last 3 messages: do NOT send it again. Only if useful, remind in a few "
                    "words ('Please share your dates to check availability.'). " + note)
        if any(not k.startswith("staff:") and k != "confirmed" for k in sent) and not note.startswith(ALREADY_SENT):
            note = f"{ALREADY_SENT} {note}"  # every tool that sent the guest something says so first
        return {"ok": ok, "facts": facts, "sent": sent, "next_step": enq.next_step, "note": note}

    @staticmethod
    def _sig(enq: Enquiry) -> str:
        """The stay the guest was told about (an extra-bed answer alone is not a new stay)."""
        return json.dumps([enq.place, str(enq.check_in), str(enq.check_out), enq.adults, enq.rooms, enq.room_picks,
                           enq.early_checkin, enq.booking_id, enq.paid], default=str, sort_keys=True)

    def _mark_told(self, result: dict[str, Any], before: Enquiry, start: int) -> dict[str, Any]:
        """Owner, 2026-11-26: no repeated lines. Every result says `changed` (the stay or booking changed, or something
        went to the guest) and `already_told` (what the guest was told earlier for this same stay)."""
        if not isinstance(result, dict):
            return result
        repo = self.bot.repo
        enq = Enquiry.load(repo, self.phone)
        sig = self._sig(enq)
        sent = [k for k in self.out.keys[start:] if not k.startswith("staff:") and k != "confirmed"]
        changed = sig != self._sig(before) or bool(sent)
        told = enq.told if (enq.told or {}).get("sig") == sig else {"sig": sig, "items": []}
        already = list(told["items"])
        facts = result.get("facts") or {}
        new = []
        if facts.get("available") is True:
            new += ["rooms_available", "rooms_sentence"]
        if facts.get("form_lines"):
            new.append("form")
        if facts.get("missing") == ["place"]:
            new.append("location_question")
        if facts.get("price") and "get_price" in self.ran[-1:]:
            new.append("price")
        if facts.get("summary_and_link_sent") or facts.get("new_summary_and_link_sent"):
            new.append("summary_and_link")
        told["items"] = already + [x for x in new if x not in already]
        if told != enq.told:
            enq.told = told
            enq.save(repo, self.phone)
        result["changed"], result["already_told"] = changed, already
        if not changed and already:
            result["note"] = ("Nothing changed in the stay. Reply in ONE message: 'Ok.' ONLY if the guest agreed or "
                              "answered a yes / no question; if they asked something, answer "
                              "it in one short line from facts (no 'Ok.'). Then ONLY the open step (next_step): a question "
                              "not answered yet (extra bed) is asked again in one short line. Never repeat anything in "
                              "already_told. " + str(result.get("note") or ""))
        return result

    def _pick_check(self, prop: Property, ids: list[str], ci: date, co: date) -> list[dict[str, Any]]:
        """Each room type the guest named: how many they asked for, how many are free on their dates (their own hold
        not counted) and how many adults one room holds."""
        repo, now = self.bot.repo, self.bot.clock.now()
        out = []
        for rid in dict.fromkeys(ids):
            rt = repo.get_room_type(rid)
            if rt is None:
                continue
            free = repo.free_rooms(rt, ci, co, now, self.phone)
            asked = ids.count(rid)
            out.append({"room_type": rt.name, "asked": asked, "free_rooms": free, "free": free >= asked,
                        "max_adults_per_room": av.room_cap(rt)})
        return out

    def _group_too_big(self, prop: Property, ci: date, co: date, adults: int) -> tuple[int, int] | None:
        """(free rooms, most adults they hold) when the free ACTIVE rooms on these dates are too few for the group;
        None when they can hold it or nothing at all is free (that is the plain 'not available' answer)."""
        rooms, most = self._free_capacity(prop, ci, co)
        return (rooms, most) if rooms and most < adults else None

    def _free_capacity(self, prop: Property, ci: date, co: date) -> tuple[int, int]:
        """(free ACTIVE rooms on these dates, the most adults they hold at 3 per room incl. extra bed)."""
        repo, now = self.bot.repo, self.bot.clock.now()
        free = [(rt, repo.free_rooms(rt, ci, co, now, self.phone)) for rt in repo.list_room_types(prop.id)]
        return (sum(n for _, n in free if n > 0), sum(n * av.room_cap(rt) for rt, n in free if n > 0))

    def _big_group(self) -> dict[str, Any]:
        """The big-group record of this guest: {key: resort|check-in|check-out|adults, prop, ci, co, adults, free, most,
        booked?: {rooms, adults}, booked_alerted?}. {} when none."""
        saved = self.bot.repo.get_state(self.phone).get(BIG_GROUP_KEY)
        return saved if isinstance(saved, dict) else {}

    def _save_big_group(self, record: dict[str, Any]) -> None:
        state = self.bot.repo.get_state(self.phone)
        state[BIG_GROUP_KEY] = record
        self.bot.repo.set_state(self.phone, state)

    def _big_group_text(self, prop: Property, rec: dict[str, Any], extra: str = "") -> str:
        repo = self.bot.repo
        guest = repo.get_guest(self.phone)
        ci, co, adults = date.fromisoformat(rec["ci"]), date.fromisoformat(rec["co"]), int(rec["adults"])
        per_room = max((av.room_cap(rt) for rt in repo.list_room_types(prop.id)), default=3)
        nights = (co - ci).days
        return (f"Big group enquiry 👥\n"
                f"Guest: {(guest.name if guest and guest.name else 'not given')} ({display_phone(self.phone)})\n"
                f"Resort: {self.bot._place_label(prop)}\n"
                f"Dates: {ci.strftime('%d %b %Y')} – {co.strftime('%d %b %Y')} ({nights} night{'s' if nights != 1 else ''})\n"
                f"Adults: {adults}\n"
                f"Free now: {rec['free']} rooms (up to {rec['most']})\n"
                f"Needs: about {-(-adults // per_room)} rooms" + (f"\n{extra}" if extra else ""))

    def _big_group_booked_alert(self, booking_id: str) -> None:
        """When the booking link for the accepted free rooms is made: the team's alert again, with one more line,
        once per enquiry."""
        rec, b = self._big_group(), self.bot.repo.get_booking(booking_id)
        if not rec.get("booked") or rec.get("booked_alerted") or b is None:
            return
        if (b.property_id, b.check_in.isoformat(), b.check_out.isoformat()) != (rec["prop"], rec["ci"], rec["co"]):
            return
        prop = self.bot.repo.get_property(b.property_id)
        if prop is None:
            return
        held = self.bot.repo.list_group(b) or [b]
        rooms, booked = sum(x.rooms for x in held), sum(x.adults for x in held)
        left = max(int(rec["adults"]) - booked, 0)
        self.out.staff("staff:big_group", self._big_group_text(
            prop, rec, f"Guest booked {rooms} rooms for {booked}; {left} adults still need rooms."),
            self.bot.staff_numbers(prop.id))
        self._save_big_group({**rec, "booked_alerted": True})

    def _said_recently(self, text: str) -> bool:
        """This text (nearly) is among the bot's last 3 messages."""
        from app.resort.agent.outbox import near_same
        outs = [m.text for m in self.bot.repo.list_chat(self.phone, limit=20) if m.direction == "out"][-3:]
        return any(near_same(text, o) for o in outs)

    def _stay_in_guest_words(self, doc: dict[str, Any]) -> str:
        """The enabled stay the guest wrote in this message ('tent', 'a frame', 'tent stay'), by its name or id in one or two
        words: a fact check against the dashboard, never a reading of intent. '' when none."""
        words = _words(self.guest_text or "")
        for size in (2, 1):
            for i in range(len(words) - size + 1):
                if hit := packages.stay_for(doc, " ".join(words[i:i + size])):
                    return hit["name"]
        return ""

    def _paid_no_enquiry(self, enq: Enquiry) -> Any:
        """The guest's latest booking when it is PAID and no new enquiry or open link has started since, else None."""
        latest = next(iter(self.bot.repo.list_bookings(phone=self.phone, limit=1)), None)
        if latest is None or latest.status not in ("paid", "checked_in", "checked_out") or self.bot._open_hold(self.phone):
            return None
        return latest if (enq.paid or not enq.active) else None

    def _form_recent(self, lines: list[str]) -> bool:
        """The same form lines are in one of the bot's last 3 messages (owner, 2026-11-26: never the same form twice)."""
        want = {str(ln).strip().lower() for ln in lines if str(ln).strip()}
        outs = [m.text for m in self.bot.repo.list_chat(self.phone, limit=20) if m.direction == "out"][-3:]
        for text in outs:
            if "please share these details" in text.lower():
                got = {ln.strip().lower() for ln in text.split("\n")[1:] if ln.strip().endswith(":")}
                if got == want:
                    return True
        return False

    def _only_resort(self) -> Property | None:
        """The one open resort, when there is exactly one: then the place is never asked."""
        places = [p for p in self.bot._places() if p.active]
        return places[0] if len(places) == 1 else None

    def _guest_words(self) -> list[str]:
        """Every word the guest wrote in this conversation (since a restart or a long gap), this turn's message too."""
        rows = self.bot.repo.list_chat(self.phone, limit=200)
        said = [m.text for m in rows[conversation.start_index(rows):] if m.direction == "in"]
        # a place in Malayalam / Tamil / Hindi script (ആലപ്പുഴ) is compared in English letters too (live voice, 2026-11-26)
        return [w for text in [*said, self.guest_text or ""]
                for w in _words(text) + _words(to_latin(text)) + _words(latin_places(text))]

    def _place_said(self, place: str) -> bool:
        """The place the AI passed is one the guest wrote in this chat: its own words, or a dashboard name / alias of the
        resort it stands for, as written or misspelt. A fact check against the dashboard, never a reading of intent."""
        if self.guest_text is None:
            return True  # not a guest turn (code calling the tool itself)
        if self._answers_location_question(place):
            return True  # '2nd one' / 'the second' to the location question: the town it means was offered
        said = set(self._guest_words())
        own = [w for w in _words(place) if len(w) >= 3]
        if own and all(any(same_name(s, w) for s in said) for w in own):
            return True
        props = [p for p in self.bot.repo.list_properties(active_only=False) if self._names_place(p, place)]
        return any(same_name(s, n) for p in props for n in self.bot._place_words(p) for s in said)

    def _answers_location_question(self, place: str) -> bool:
        """The guest is answering our location question: our last message listed the open towns, the guest's reply is
        short, and the place the AI passes is one of those open towns. Code only checks that the town was offered; the AI
        decides which one the guest means (a reply such as '2nd one' names no town in its own words)."""
        if not self.guest_text or len(self.guest_text.split()) > 6:
            return False
        outs = [m for m in self.bot.repo.list_chat(self.phone, limit=10) if m.direction == "out"]
        if not outs:
            return False
        last = outs[-1].text or ""
        offered = [t for t in open_towns(self.bot) if t.casefold() in last.casefold()]
        if len(offered) < 2:
            return False
        prop = self._our_place(place)
        return prop is not None and prop.active and any(t.casefold() in place.casefold() or
                                                        same_name(place.casefold(), t.casefold()) for t in offered)

    def _names_place(self, prop: Property, place: str) -> bool:
        """The AI's `place` is this resort: one of its dashboard names or aliases, as written or misspelt (a 5-letter start
        is enough: 'Kanthal')."""
        names = self.bot._place_words(prop)
        return any(same_name(w, n) or (len(w) >= 5 and n.startswith(w[:5])) for w in _words(place) for n in names)

    def _our_place(self, place: str) -> Property | None:
        """The open resort the AI's `place` names, or None when it names none of ours (or more than one)."""
        hits = [p for p in self.bot._places() if p.active and self._names_place(p, place)]
        return hits[0] if len(hits) == 1 else None

    def _towns_and(self) -> str:
        return towns_and(self.bot)

    def _numbers(self, prop: Property | None) -> str:
        """The team's number for this resort, as the guest is given it (one number, one source)."""
        return team_number(self.bot, prop)

    def _room(self, rooms: list[RoomType], name: str) -> RoomType | None:
        """A room type by the name the AI passed (any case, a part of the name, or a close spelling)."""
        return pp.find_room(self.bot, rooms, name)

    def _closed_place(self, place: str) -> Property | None:
        """A resort switched off in the dashboard that the AI's `place` names (and no open resort does)."""
        if self.bot._named_place(place) is not None:
            return None
        return self.bot._closed_place(place, True)

    def _picks(self, prop: Property, picks: list[dict[str, Any]], exclude: list[str]
               ) -> tuple[list[str], list[dict[str, Any]], str]:
        """The AI's room choices as room type ids (one per room), the picks to remember, and a problem text ('' = ok)."""
        rooms = self.bot.repo.list_room_types(prop.id)
        ids: list[str] = []
        for p in picks:
            number = str(p.get("room_number") or "").strip().lstrip("#")
            if number:
                rt = next((r for r in rooms if number in r.room_list), None)
                if rt is None:
                    return [], [], f"there is no room {number}; the room numbers are in the FACTS"
            elif str(p.get("room_type") or "").strip():
                rt = self._room(rooms, str(p["room_type"])) or self.bot._room_named(str(p["room_type"]), rooms)
                if rt is None:
                    return [], [], f"there is no room type '{p['room_type']}'; the room types are in the FACTS"
            else:
                continue
            ids += [rt.id] * max(1, int(p.get("count") or 1))
        if not ids and exclude:
            gone = {rt.id for name in exclude if (rt := self._room(rooms, str(name))) is not None}
            others = [rt for rt in rooms if rt.id not in gone]
            if not others:
                return [], [], "every room type was excluded; ask the guest which room they want"
            ids = [others[0].id]  # the owner's top-priority room type the guest did not rule out
        kept = [{"room_type": next(r.name for r in rooms if r.id == i), "count": ids.count(i)} for i in dict.fromkeys(ids)]
        return ids, kept, ""

    def _plan(self, prop: Property, bk: dict[str, Any], wanted: int) -> tuple[list[dict[str, Any]], list[tuple[RoomType, int]] | None]:
        """The rooms the stay needs: [{rt, rooms, beds}] from the existing room-priority code, or [] when none is free."""
        bot = self.bot
        mix = bot._mix(prop, bk, wanted)
        if mix:  # the top room type cannot take the whole group: its free rooms first, then the next room type
            return [{"rt": rt, "rooms": n, "beds": 0} for rt, n in mix], mix
        fits = bot._fits(prop, bk)
        if not fits:
            return [], None
        rt, ok = fits[0]
        rooms = wanted if wanted in ok else ok[0]
        return [{"rt": rt, "rooms": rooms, "beds": 0}], None  # an extra bed is never added by itself (_apply_beds)

    @staticmethod
    def _apply_beds(parts: list[dict[str, Any]], beds: int) -> None:
        """The extra beds the guest said yes to (or asked for), at most one per room, over the rooms in order."""
        left = max(0, beds)
        for part in parts:
            part["beds"] = min(left, part["rooms"])
            left -= part["beds"]

    def _price_of(self, prop: Property, parts: list[dict[str, Any]], ci: date, co: date,
                  early: bool = False, adults: int | None = None) -> dict[str, Any]:
        """Totals from the dashboard rates now (an early check-in adds its fee per room). These are the only amounts the
        AI may use."""
        total = advance = fee_total = 0
        rates: set[int] = set()
        # the adults of the stay, split over the parts (each category's own default first): the per-person price uses it
        split = (av.split_adults([(part["rt"], part["rooms"]) for part in parts], adults) if adults is not None
                 else [None] * len(parts))
        for part, here in zip(parts, split):
            part["adults"] = here
            q = av.quote(prop, part["rt"], self.bot.repo.list_rate_rules(part["rt"].id), ci, co, part["rooms"], part["beds"],
                         adults=here)
            fee = prop.early_checkin_rate * part["rooms"] if early else 0
            part_total = q.total + fee
            part_advance = av.advance_for(prop, part_total) if fee else q.advance  # the property's percentage
            total += part_total
            advance += part_advance
            fee_total += fee
            rates |= {rate for _, rate in q.per_night}
            part["total"], part["advance"] = part_total, part_advance
        price: dict[str, Any] = {"total": total, "advance_now": advance, "balance_at_property": total - advance}
        if fee_total:
            price["early_checkin_fee"] = fee_total
        if len(rates) == 1 and len(parts) == 1:
            price["per_room_per_night"] = rates.pop()
        return price

    # ------------------------------------------------------------------ update_enquiry

    def _start_companion(self, cur: Enquiry) -> Enquiry | None:
        """A companion enquiry for this chat's latest PAID package booking: same place and dates, one adult (the companion).
        Saved under its own key; the paid enquiry is not touched. None when the guest has no paid package booking."""
        today = self.bot._today()
        paid = [pb for pb in self._paid_packages() if pb["check_out"] >= today.isoformat()]
        if not paid:
            return None
        # the guest's own paid booking, never an earlier companion's (2026-12-13: a second companion once looked like a
        # copy of the first); only companion bookings paid → the paid booking they belong to
        own = [pb for pb in paid if not pb.get("companion_of")]
        pb = max(own or paid, key=lambda b: b["check_in"])
        root = pb["id"] if not pb.get("companion_of") else str(pb["companion_of"]).split("/")[0]
        companion = Enquiry(language=cur.language, place=pb["property_id"], check_in=date.fromisoformat(pb["check_in"]),
                            check_out=date.fromisoformat(pb["check_out"]), adults=1, per_person=True,
                            companion_of=root, companion_id=packages.new_id("CP"))
        companion.save(self.bot.repo, self.phone)
        return companion

    def _paid_room(self, paid_pb: dict[str, Any], stay: dict[str, Any]) -> int:
        """Adults the PAID booking's own unit(s) can still take (max per unit minus those already in it), for its stay only."""
        if paid_pb["stay_id"] != stay["id"]:
            return 0
        hi = packages.capacity(stay)[2]
        return sum(max(0, hi - occ) for occ in (paid_pb.get("occupancy") or []))

    def update_enquiry(self, args: dict[str, Any]) -> dict[str, Any]:
        bot, phone = self.bot, self.phone
        repo, today = bot.repo, bot._today()
        start = len(self.out.keys)
        cur = Enquiry.load(repo, phone)
        if cur.companion_of and cur.package_booking_id is None and cur.touched_at and (
                datetime.fromisoformat(cur.touched_at) < bot.clock.now() - timedelta(hours=12)):
            clear_companion(repo, phone)  # a companion that never made a booking and went silent 12 h: the chat is its own again
            cur = Enquiry.load(repo, phone)
        if args.get("companion") and cur.companion_of is None and (companion := self._start_companion(cur)) is not None:
            cur = companion  # a companion enquiry: the paid enquiry is never written to from here on
        if cur.paid:  # a paid stay is over: a new enquiry starts (the language is kept)
            cur = Enquiry(language=cur.language)
        style = _style(args, cur.language, self.guest_text or "")
        lang = I18N_LANG[style]
        enq = Enquiry.from_dict(cur.to_dict())
        enq.language = style
        # 12 hours of silence: the asked-marks are cleared, the saved values stay (the next question may be asked again)
        now_msg = bot.clock.now()
        if cur.touched_at and now_msg - datetime.fromisoformat(cur.touched_at) > timedelta(hours=12):
            enq.asked = {}
        enq.touched_at = now_msg.isoformat()
        held = bot._open_hold(phone)
        enq.booking_id, enq.link_open = (held[0].id, True) if held else (None, False)
        paid_up = [b for b in repo.list_bookings(phone=phone, limit=10)
                   if b.status in ("paid", "checked_in") and b.check_out >= today]
        if args.get("change_existing") and paid_up and not held:
            # owner, 2026-11-26: a PAID booking is never changed or cancelled by the agent: nothing is touched or sent
            prop0 = repo.get_property(paid_up[0].property_id)
            return self._result(False, {"paid_booking_cannot_be_changed": av.fmt_range(paid_up[0].check_in,
                                                                                         paid_up[0].check_out),
                                        "numbers": self._numbers(prop0)}, start, cur,
                                "Nothing was changed. Call talk_to_owner(change_or_cancel_paid, staff_note=what the "
                                "guest wants to change), then reply \"Please contact the team directly: {numbers}\".")

        def done(ok: bool, facts: dict[str, Any], note: str) -> dict[str, Any]:
            facts = {**not_ours, **facts}
            enq.started = True
            if "available" in facts:  # a room check ran NOW: the saved (older) check no longer matters
                enq.checked_at, enq.saved_on = bot.clock.now().isoformat(), None
            if enq.dates_passed and (enq.check_in is None or enq.check_in >= today) and (
                    args.get("check_in") or args.get("check_out")):
                enq.dates_passed = False
            enq.save(repo, phone)
            if enq.place and (known := repo.get_property(enq.place)) is not None:
                facts.setdefault("resort", bot._place_label(known))  # the resort code resolved (the eval checks it)
            return self._result(ok, facts, start, enq, note)

        # 1. the place: only one the guest wrote in this chat counts (else it is ignored); unknown -> the owner's
        # location question; switched off -> closed_place; not one of ours -> not_our_place
        place = str(args.get("place") or "").strip()
        if place and latin_places(place) != place:  # the AI passed it in native script: compared in English letters
            place = " ".join(_words(latin_places(place))) or to_latin(place)
        elif place:
            place = to_latin(place)
        ignored = ""
        if place and not self._place_said(place):
            ignored, place = place, ""  # the AI's own guess: never taken
        prop: Property | None = None
        not_ours: dict[str, Any] = {}
        if place:
            if closed := self._closed_place(place):
                return done(True, {"place": place, "available": False, "resort_closed_now": True,
                                   "closed_town": (closed.city or closed.place or closed.name).split(",")[0].strip(),
                                   "towns": self._towns_and()}, SENT_NOTE)
            prop = self._our_place(place)
            if prop is None and self._only_resort() is None:  # a town we have no resort in
                enq.place = None
                return done(True, {"place": place, "ours": False, "towns": self._towns_and()}, SENT_NOTE)
            if prop is None:  # one resort only: the guest is told, and the booking goes on with it
                not_ours = {"place_not_ours": place, "towns": self._towns_and()}
        if prop is None and cur.place:
            prop = repo.get_property(cur.place)
        if prop is None and held:
            prop = repo.get_property(held[0].property_id)
        if prop is None or not prop.active:
            prop = self._only_resort()  # one resort only: the place is set and the location question never goes
        if prop is None or not prop.active:
            enq.place = None
            # everything the guest already gave is kept, so the room check runs as soon as the place comes (2026-11-26)
            try:
                ci_p, co_p = _date_parts(args.get("check_in")), _date_parts(args.get("check_out"))
                ci0 = build_check_in(ci_p, today)[0] if ci_p else None
                co0 = build_check_out(co_p, ci0 or cur.check_in or today) if co_p else None
                if ci0 and co0 is None and (n0 := _int(args, "nights")):
                    co0 = ci0 + timedelta(days=n0)
                enq.check_in, enq.check_out = ci0 or cur.check_in, co0 or cur.check_out
            except (ValueError, TypeError):
                pass
            enq.adults = _int(args, "adults", cur.adults)
            enq.rooms = _int(args, "rooms", cur.rooms) or None
            facts = {"missing": ["place"], "towns": towns_or(bot)}
            if ignored:
                facts["place_ignored"] = f"the guest has not written '{ignored}' in this chat"
            return done(True, facts, SENT_NOTE)
        enq.place = prop.id
        enq.per_person = prop.pricing == PER_PERSON
        if enq.per_person and not args.get("stay_type") and not enq.stay_type:
            # the AI did not pass the stay the guest just named: the dashboard's stay names are checked against the guest's words
            if named := self._stay_in_guest_words(packages.doc_of(prop)):
                args = {**args, "stay_type": named}
        if enq.per_person and args.get("stay_type"):  # saved as soon as the guest names it, even before the dates
            if hit := packages.stay_for(packages.doc_of(prop), str(args["stay_type"])):
                enq.stay_type = hit["id"]
                if enq.asked.pop("stay", None):  # the question is answered: it may be asked again only after a change
                    enq.asked["stay_chosen"] = 1  # a stay picked in answer to 'Which one do you prefer ?' (owner, 2026-12-16)
        wish, enq.photo_wish = cur.photo_wish, None  # photos asked for before the resort was known

        # the stay as the AI passes it; what it leaves out stays as saved (a field the AI forgets is never lost)
        # the dates: the AI copies only what the guest said ({day, month, year}); code builds them (fix round 3)
        try:
            ci_parts, co_parts = _date_parts(args.get("check_in")), _date_parts(args.get("check_out"))
            ci, full = build_check_in(ci_parts, today) if ci_parts else (None, False)
            base = ci or cur.check_in or today
            co = build_check_out(co_parts, base) if co_parts else None
        except (ValueError, TypeError):
            return done(False, {"problem": "check_in / check_out must be {day, month, year} with only what the guest said"},
                        "Fix the dates and call again.")
        nights = _int(args, "nights")
        if ci and co is None:
            if nights:
                co = ci + timedelta(days=nights)
            elif cur.check_in and cur.check_out:  # a new check-in keeps the number of nights
                co = ci + (cur.check_out - cur.check_in)
        ci = ci or cur.check_in
        co = co or (ci + timedelta(days=nights) if ci and nights else cur.check_out)
        adults = _int(args, "adults", cur.adults)
        children = 0  # children are not asked and not counted (owner, 2026-11-24)
        wanted = _int(args, "rooms", cur.rooms) or 0
        beds_arg = _int(args, "extra_beds", cur.extra_beds) or 0
        picks_arg = args["room_picks"] if args.get("room_picks") is not None else cur.room_picks
        if args.get("exclude_room_types") and args.get("room_picks") is None:
            picks_arg = []
        ids, kept, problem = self._picks(prop, list(picks_arg or []), list(args.get("exclude_room_types") or []))
        if problem:
            return done(False, {"problem": problem}, "Tell the guest nothing invented; ask which room they mean.")

        # 3. a full date that has passed, or a date without a year that passed only days ago (up to 30), is told
        if ci and full and ci < today:  # full = told by build_check_in
            enq.check_in = enq.check_out = None
            return done(True, {"problem": f"the check-in date {_label(ci)} has passed"}, SENT_NOTE)
        if ci and co and (problem := av.check_dates(ci, co, today)):
            return done(False, {"problem": problem}, "Ask the guest for the correct dates in one short line.")

        if args.get("accept_free_rooms") and ci and co:
            # owner, 2026-11-27: a big group takes the rooms that ARE free: all of them (or the number the guest said),
            # with as many adults as they hold at 3 per room; then the normal flow (extra bed, name / mobile, link)
            free_n, most = self._free_capacity(prop, ci, co)
            rec = self._big_group()
            same = (rec.get("prop"), rec.get("ci"), rec.get("co")) == (prop.id, ci.isoformat(), co.isoformat())
            group = int(rec["adults"]) if same else adults
            if free_n and group > most:
                rooms_take = wanted if 0 < wanted <= free_n else free_n
                adults = min(group, most if rooms_take == free_n
                             else rooms_take * av.largest_room_cap(self.bot.repo.list_room_types(prop.id)), most)
                wanted = rooms_take
                if not same:  # accepted without the group message this enquiry: remembered so the team alert works
                    rec = {"key": f"{prop.id}|{ci.isoformat()}|{co.isoformat()}|{group}", "prop": prop.id,
                           "ci": ci.isoformat(), "co": co.isoformat(), "adults": group, "free": free_n, "most": most}
                self._save_big_group({**rec, "booked": {"rooms": rooms_take, "adults": adults}})
        enq.check_in, enq.check_out, enq.adults, enq.children = ci, co, adults, None
        enq.extra_beds = beds_arg
        enq.rooms = wanted or None
        early = cur.early_checkin if args.get("early_checkin") is None else bool(args["early_checkin"])
        if early and not (prop.early_checkin_time and prop.early_checkin_rate):
            enq.early_checkin = False
            return done(False, {"problem": "early check-in is not offered at this resort"},
                        "Give the owner's numbers with talk_to_owner; never promise it.")
        enq.early_checkin = early

        # 2. dates or persons missing: the owner's form with only the missing lines
        if not (ci and co and adults and adults >= 1):
            facts = {}
            if wish and wish.get("insist"):  # photos asked (and insisted on) before the resort was known go first
                facts = self._photos(enq, prop, str(wish.get("kind") or "default"), str(wish.get("room_type") or ""), lang)
            reason = str(args.get("reason") or "booking")
            got = {"check_in": bool(ci), "check_out": bool(co), "persons": bool(adults), "rooms": wanted}
            return done(True, {**facts, "missing": enq.missing,
                               "form_lines": pp.form_lines(got, prop.adult_min_age, prop.pricing == PER_PERSON),
                               "form_reason": reason if reason in pp.FORM_REASONS else "booking"}, SENT_NOTE)

        # 2a. a per-person resort (Kanthalloor): the package for the nights, then the stay type; no rooms asked or checked
        if prop.pricing == PER_PERSON:
            return self._per_person(prop, enq, cur, args, ci, co, adults, done)

        # 2b. the room count is the guest's to give (owner, 2026-11-28): the guest count never decides it. Until the guest
        # says how many rooms (a number, or the rooms they picked) the question goes and no room is checked or allocated
        if not wanted and not ids and not (held and held[0].rooms) and not args.get("accept_free_rooms"):
            # an open booking already has its rooms; a big group's yes to 'book the available rooms' is the count itself
            self.out.text("ask_rooms", t("ask_rooms", lang))
            return done(True, {"place": bot._place_label(prop), "check_in": ci.isoformat(), "check_out": co.isoformat(),
                               "nights": (co - ci).days, "adults": adults, "missing": ["rooms"], "rooms_question": True},
                        "The question 'How many rooms would you need?' was sent by code: reply nothing more about rooms. "
                        "If the guest is unsure, explain their options in your own words from tool results only, and "
                        "allocate no rooms until they confirm a number.")

        # 4. everything is known: the room check
        pref, pick = ("", [])
        if len(set(ids)) == 1:
            pref = ids[0]
        elif len(ids) > 1:
            pick = ids
        counted = args.get("room_picks") is not None and any(int(p.get("count") or 0) for p in picks_arg or [])
        if ids and (len(set(ids)) > 1 or counted):
            wanted = len(ids)  # the guest counted the rooms (or mixed room types): that is how many are checked
        bk: dict[str, Any] = {"property_id": prop.id, "check_in": ci.isoformat(), "check_out": co.isoformat(),
                              "adults": adults, "children": 0, "rooms": wanted, "own": phone}
        if pick:
            bk["pick"] = pick
        if pref:
            bk["pref"] = pref
        said_rooms = wanted
        least = av.fewest_rooms(repo.list_room_types(prop.id), adults, children)
        notes: dict[str, Any] = {}  # facts the AI tells the guest along with the room check
        if wanted and least and wanted < least:  # at most 3 per room: the minimum is said and the check goes on
            notes["min_rooms_for_persons"] = least
            wanted = bk["rooms"] = least
        enq.rooms = said_rooms or None  # only what the guest asked for is remembered, never the code's own minimum
        picked_before = (cur.checked or {}).get("pref", "")
        if pref and not bot._fits(prop, bk):  # the picked room cannot take them on these dates
            prt = repo.get_room_type(pref)
            notes["picked_room_not_free"] = prt.name if prt else ""
            pref = ""
            bk.pop("pref", None)
            kept, enq.room_picks = [], []
        else:
            enq.room_picks = kept
        if ids:  # owner, 2026-11-26: every room type the guest named is checked for THEIR dates, one by one
            notes["picked_rooms_check"] = self._pick_check(prop, ids, ci, co)
        parts, mix = self._plan(prop, bk, wanted)
        if not parts and not wanted:
            # owner, 2026-11-27: 2 per room does not fit, but 3 per room (extra bed) in the free rooms does (15 adults, 6
            # free rooms -> 5 rooms): the NORMAL flow with the fewest rooms that work, and the extra-bed question
            free_n, most = self._free_capacity(prop, ci, co)
            if free_n and most >= adults:
                for n in range(max(least or 1, 1), free_n + 1):
                    parts, mix = self._plan(prop, {**bk, "rooms": n}, n)
                    if parts:
                        wanted = bk["rooms"] = n
                        break
        if ids and parts and {p["rt"].id for p in parts} != set(ids):
            # the picks were not used as asked: say why (never a silent switch to other rooms)
            check = notes["picked_rooms_check"]
            if not all(c["free"] for c in check):
                notes["picks_not_used"] = "not every picked room type is free on these dates (see picked_rooms_check)"
            else:
                cap = sum(c["max_adults_per_room"] * c["asked"] for c in check)
                notes["picks_not_used"] = (f"the picked rooms are free but hold at most {cap} adults; {adults} adults "
                                           "asked (an extra bed or one more room would be needed)")
        if early and mix:
            enq.early_checkin = False
            return done(False, {"problem": "early check-in for a stay over two room types is arranged by the owner"},
                        "Use talk_to_owner for this.")
        if not parts and (big := self._group_too_big(prop, ci, co, adults)):
            # owner, 2026-11-27: the free ACTIVE rooms cannot hold the group. CODE sends the owner's text word for word;
            # the AI adds nothing (no link, no pay ask, no room details); the team gets one alert per enquiry
            free_n, most = big
            if held:  # the open booking stays as it was
                for f in ("check_in", "check_out", "adults", "rooms", "room_picks", "extra_beds", "early_checkin",
                          "checked"):
                    setattr(enq, f, getattr(cur, f))
            key = f"{prop.id}|{ci.isoformat()}|{co.isoformat()}|{adults}"
            facts_big = {"available": False, "group_too_big": True, "free_rooms": free_n, "max_people": most}
            before = self._big_group()
            if before.get("key") == key and free_n > int(before.get("free") or 0):
                # owner, 2026-11-27: more rooms are free than when the message went (still too few): the message once
                # more with the NEW numbers (no new team alert)
                self._save_big_group({**before, "free": free_n, "most": most})
                self.out.text("group_too_big", t("group_too_big", lang, free_rooms=free_n, max_people=most,
                                                 numbers=self._numbers(prop)))
                return done(True, {**facts_big, "owner_message_sent": True, "more_rooms_now": True},
                            f"More rooms are free now; the owner's message went again with the new numbers. Your "
                            f"reply() is ONLY: \"Do you want to book the available {free_n} rooms for {most} people?\"")
            if before.get("key") == key:
                # owner, 2026-11-27: the message goes ONCE per enquiry; after that the AI answers in its own words
                return done(True, {**facts_big, "adults": adults, "group_message_already_sent": True,
                                   "numbers": self._numbers(prop)},
                            "The owner's message about the free rooms already went, with the question 'Do you want to "
                            "book the available {free_rooms} rooms for {max_people} people?': never send either again. "
                            "Only an explicit yes to that question or an explicit request ('book the available rooms', "
                            "'book those 4 rooms') → update_enquiry with accept_free_rooms=true (and rooms if they said a "
                            "number). 'ok' / 'fine' / 'hmm' / 'thanks' are NOT a yes: a short reply only, no booking. "
                            "'No' → ask briefly what they'd like (other dates, fewer people, or call the team). The "
                            "guest asks again for rooms / the whole group → answer in your own words with these "
                            "numbers, e.g. 'For {adults} people we can offer {free_rooms} rooms (up to {max_people} "
                            "people). Do you want to book those, or talk to the team for more?' Never a bare team "
                            "handoff, never 'Okay 👍' to a question; no link, no pay ask.")
            self._save_big_group({"key": key, "prop": prop.id, "ci": ci.isoformat(), "co": co.isoformat(),
                                  "adults": adults, "free": free_n, "most": most, "asked": True})
            self.out.text("group_too_big", t("group_too_big", lang, free_rooms=free_n, max_people=most,
                                             numbers=self._numbers(prop)))
            self.out.staff("staff:big_group", self._big_group_text(prop, self._big_group()),
                           self.bot.staff_numbers(prop.id))
            return done(True, {**facts_big, "owner_message_sent": True},
                        f"The owner's message went. Your reply() is ONLY this one question, in the guest's language: "
                        f"\"Do you want to book the available {free_n} rooms for {most} people?\" Nothing else: no "
                        "link, no pay ask, no room details, no other rooms.")
        rec = self._big_group()
        if parts and rec.get("prop") == prop.id and rec.get("ci") == ci.isoformat() and                 rec.get("co") == co.isoformat() and not rec.get("booked") and not rec.get("fits_told") and                 int(rec.get("adults") or 0) <= adults:
            # owner, 2026-11-27: the live re-check finds the big group now fits (rooms switched on): told once, then
            # the normal flow (rooms sentence, photos, extra bed, name / mobile)
            self._save_big_group({**rec, "fits_told": True})
            self.out.text("group_fits", f"Good news, rooms are now available for your {adults} people.")
            notes["group_now_fits"] = True
        if not parts:  # not available: never a dead end (extra-bed offer, or the nearest free dates)
            scratch: dict[str, Any] = {"lang": lang}
            text = bot._no_room_answer(scratch, prop, bk, ci, co, adults, children, wanted)
            facts: dict[str, Any] = {**notes, "available": False, "check_in": ci.isoformat(),
                                     "check_out": co.isoformat()}
            if scratch.get("alt_dates"):
                facts["free_dates"] = scratch["alt_dates"]
            elif scratch.get("suggest_rooms"):
                facts["free_with_extra_beds_in_rooms"] = scratch["suggest_rooms"]
            elif text != t("rooms_none", lang):
                facts["group_bigger_than_all_free_rooms"] = True
            if held:  # owner, 2026-11-26: a change that is not free changes nothing; the old link stays valid
                for f in ("check_in", "check_out", "adults", "rooms", "room_picks", "extra_beds", "early_checkin",
                          "checked"):
                    setattr(enq, f, getattr(cur, f))
                facts["your_booking_unchanged"] = True
                return done(True, facts, "Nothing changed: the guest's booking and payment link stay as they were. "
                            "Say 'Sorry, X is not free on your dates.' (or offer free_dates) in one short line.")
            enq.checked = {"available": False, "key": f"none|{prop.id}|{ci.isoformat()}|{co.isoformat()}|{adults}"}
            return done(True, facts, SENT_NOTE)

        quoted = sum(p["rooms"] for p in parts)
        # extra beds (owner, 2026-11-24): never added by themselves. Asked ONCE, only when a room will hold 3 adults; the
        # answer (or a bed the guest asks for on their own) comes back as extra_beds, a number (0 = no)
        shape = f"{adults}|{quoted}"
        beds_given = args.get("extra_beds") is not None
        beds = beds_arg if (beds_given or cur.bed_answered_for == shape) else 0
        if beds and not prop.extra_bed_rate:
            enq.extra_beds = 0
            return done(False, {"problem": "extra beds are not offered at this resort"},
                        "Give the owner's numbers with talk_to_owner; never promise one.")
        # the threshold is the SELECTED room categories' own saved defaults (never the lowest across all categories)
        threes = av.rooms_needing_extra_bed([(p["rt"], p["rooms"]) for p in parts], adults) if prop.extra_bed_rate else 0
        capped = 0  # the answer was more than the rooms that hold 3 adults: capped, and the guest is told the maximum
        if threes and beds > threes:
            beds, capped = threes, threes
        elif beds > quoted:
            enq.extra_beds = 0
            return done(False, {"problem": f"at most one extra bed per room ({quoted} room(s))"},
                        "Call again with a smaller extra_beds.")
        self._apply_beds(parts, beds)
        enq.extra_beds = beds
        asking = bool(threes)
        enq.bed_answered_for = shape if beds_given else (shape if cur.bed_answered_for == shape else None)
        pending = asking and enq.bed_answered_for != shape
        ask_now = pending and cur.bed_asked_for != shape
        enq.bed_asked_for = shape if pending else None
        base = (f"{prop.id}|{ci.isoformat()}|{co.isoformat()}|{adults}|{quoted}|{pref}|{int(early)}|{beds}")
        key = f"{base}|{int(pending)}"
        answered_only = bool((cur.checked or {}).get("extra_bed_pending")) and not pending \
            and (cur.checked or {}).get("base") == base  # only the answer to the extra-bed question came
        price = self._price_of(prop, parts, ci, co, early, adults)
        offered = [p["rt"] for p in parts]
        summary = " + ".join(_count_name(p["rooms"], p["rt"].name) for p in parts)
        enq.checked = {"available": True, "summary": summary, "rooms": quoted, "key": key, "pref": pref,
                       "base": base, "extra_bed_pending": pending, "extra_bed_max": threes,
                       "labels": list((cur.checked or {}).get("labels") or [])}
        facts = {**notes, "available": True, "place": bot._place_label(prop), "check_in": ci.isoformat(),
                 "check_out": co.isoformat(), "nights": (co - ci).days, "adults": adults,
                 "rooms": quoted, "rooms_offered": summary, "extra_beds": sum(p["beds"] for p in parts),
                 "extra_bed_question": pending, "early_checkin": early, "price": price}
        if threes:
            facts["extra_beds_max"] = threes
        if prop.extra_bed_rate and (threes or facts["extra_beds"]):  # 'extra bed cost?' is answered from this
            facts["extra_bed_per_night"] = prop.extra_bed_rate
        if pending and not ask_now:  # asked before for this layout: the AI must not ask again
            facts["extra_bed_question_already_asked"] = True
        last = (cur.checked or {}).get("key", "").split("|")
        changed = (cur.checked or {}).get("key") != key
        same_dates = last[:3] == key.split("|")[:3] or (
            bool(held) and key.split("|")[:3] == [held[0].property_id, held[0].check_in.isoformat(),
                                                  held[0].check_out.isoformat()])  # the dates on the open link
        fewer = av.fewest_rooms(repo.list_room_types(prop.id), adults, children)
        if not wanted and fewer and fewer < quoted and prop.extra_bed_rate:
            facts["fewer_rooms_possible_with_extra_beds"] = fewer
        # room_picked only when the GUEST chose a room (a room type or number in room_picks); a room the code picked by
        # priority (no pick, or only a refused type) never gets it (fix round 3)
        guest_chose = any(str(p.get("room_type") or "").strip() or str(p.get("room_number") or "").strip()
                          for p in (picks_arg or []))
        picked_now = (guest_chose and bool(pref) and picked_before != pref
                      and not (held and {b.room_type_id for b in held} == {pref}))
        if picked_now:
            facts["room_picked"] = offered[0].name
        if capped:  # more beds than rooms that hold 3 adults: capped to the maximum
            facts["extra_beds_capped_to"] = capped

        held_same = False  # is this the stay on the open link?
        if held:
            held_key = (f"{held[0].property_id}|{held[0].check_in.isoformat()}|{held[0].check_out.isoformat()}|"
                        f"{sum(b.adults for b in held)}|{sum(b.rooms for b in held)}")  # the stay ON THE LINK (its own
            # dates too: the new dates here made a date change look like the same stay, fix round 2)
            held_same = (key.split("|")[:5] == held_key.split("|") and {b.room_type_id for b in held} == {rt.id for rt in offered}
                         and ("Early check-in" in (held[0].notes or "")) == early
                         and sum(_beds_on(b) for b in held) == beds)
        closed_link = False
        if held and changed and pending and not held_same:
            # the layout changed after the link and a room will hold 3 adults: the old link is closed AT ONCE, before the
            # extra-bed answer ('old link closed on any change'); the name and mobile are kept for the new link
            stay = bot._held_stay(phone) or {}
            guest = repo.get_guest(phone)
            enq.contact = {"name": stay.get("guest_name") or (guest.name if guest else ""),
                           "mobile": stay.get("mobile") or "same", "old_ids": [b.id for b in held]}
            bot.close_old_holds(phone, set(), out=self.out)
            held, closed_link = [], True
            enq.booking_id, enq.link_open = None, False
        if held and changed and not pending:  # a change after the payment link: the old link is closed, a new link goes
            if held_same:
                return done(True, facts, UNCHANGED_NOTE)  # the same stay as the open link
            return self._relink(enq, prop, bk, parts, mix, held, lang, facts, start)
        if enq.contact and changed and not pending and not held:
            # the answer came after the link was closed: the new summary and link go at once (name and mobile are known)
            return self._relink(enq, prop, bk, parts, mix, [], lang, facts, start, contact=enq.contact)
        bed_answer = (bool((cur.checked or {}).get("extra_bed_pending")) and not pending and not held
                      and ((cur.checked or {}).get("base") or "").split("|")[:7] == base.split("|")[:7])
        if bed_answer:  # owner, 2026-11-26: the rooms sentence, then the name / mobile ask once, last; no photos again
            beds_now = sum(p["beds"] for p in parts)
            self.out.text("rooms_line", t("rooms_beds", lang, persons=adults, rooms=quoted, beds=beds_now,
                                          rate=f"{prop.extra_bed_rate:,}") if beds_now
                          else t("rooms_plain", lang, persons=adults, rooms=quoted))
            if not self._said_recently(t("ask_contact", lang)):
                self.out.text("ask_contact", t("ask_contact", lang))
            return done(True, {**facts, "rooms_sentence_and_contact_ask_sent": True},
                        "The rooms sentence and the name / mobile ask went by themselves: send nothing more unless the "
                        "guest also asked something else (then only that answer, never 'Ok.' or the ask again).")
        if not changed:
            return done(True, facts, UNCHANGED_NOTE)
        if answered_only:  # only the answer to the extra-bed question came: nothing new to show
            return done(True, facts, SENT_NOTE)
        shown = list((cur.checked or {}).get("labels") or [])  # the room labels the last room check sent
        # owner, 2026-11-26: CODE sends the availability line and the rooms sentence first, then waits, then the glimpse
        # and photos; the AI's reply (extra-bed question or the name / mobile ask) comes last
        beds_now = sum(p["beds"] for p in parts)
        rooms_line = (t("rooms_beds", lang, persons=adults, rooms=quoted, beds=beds_now, rate=f"{prop.extra_bed_rate:,}")
                      if beds_now else t("rooms_plain", lang, persons=adults, rooms=quoted))
        self.out.text("rooms_ok", t("rooms_ok", lang) + "\n" + rooms_line)
        self.out.wait(3)
        facts["availability_and_rooms_sent"] = True
        # new dates: the glimpse and the general photos, then each room's label and photos; only persons, rooms or the
        # room type changed: a new room's label and photos
        self._stay_photos(enq, prop, parts, bool(mix), price, not same_dates, shown)
        return done(True, facts, SENT_NOTE + (" The old payment link is closed: a new summary and link follow the guest's "
                                              "answer to the extra-bed question." if closed_link else ""))

    def _send_package(self, pkg: dict[str, Any], doc: dict[str, Any], photos: list[str] | None,
                      prop: Property | None = None) -> None:
        """Flow step 6, in the owner's order, sent by code: the resort's common photos and videos not sent yet (owner,
        2026-12-16: always before the package details), the header and inclusions, the photos (when a stay is chosen),
        the itinerary, then the common data (food menu and BBQ line). The owner's words only."""
        if prop is not None:
            sent = pp.sent_refs(self.bot, self.phone, self.out)
            # live, 2026-12-16: a stay's photo that is also in the common photos (the same file or name) goes under the
            # stay's name, never here: sent here first, the stay (A-Frame) got no label and no photo of its own
            stays = pd.SentPhotos({r for st in packages.enabled_stays(doc) for r in packages.photo_refs_of(st)}, sent.info)
            common = [r for r in dict.fromkeys([*prop.photo_urls, *(c["ref"] for c in doc["common_photos"])])
                      if r not in sent and r not in stays]
            if common:
                self.out.photos(f"common_photos:{len(common)}", common)
        self.out.text(f"package:{pkg['id']}", packages.header_text(pkg))
        if photos:
            self.out.photos(f"package_photos:{pkg['id']}", photos)
        self.out.text(f"itinerary:{pkg['id']}", packages.itinerary_text(pkg))
        if doc["common_text"].strip():
            self.out.text("common_data", doc["common_text"].strip())

    def _show_package(self, pkg: dict[str, Any], doc: dict[str, Any], enq: Enquiry, prop: Property) -> None:
        """Owner, 2026-12-15: the package's details (description, itinerary, food menu), once per package in a chat,
        after the resort's common photos and videos not sent yet."""
        if enq.package_shown != pkg["id"]:
            self._send_package(pkg, doc, None, prop)
            enq.package_shown = pkg["id"]

    def _send_stay_photos(self, stay: dict[str, Any]) -> int:
        """Owner, 2026-12-15: ALL of a stay's photos not sent yet in this chat, under the stay's name; none left: nothing."""
        sent = pp.sent_refs(self.bot, self.phone, self.out)
        refs = [r for r in packages.photo_refs_of(stay) if r not in sent]
        if refs:
            self.out.text(f"stay_label:{stay['id']}", f"*{stay['name']}*")
            self.out.photos(f"stay_photos:{stay['id']}", refs)
        return len(refs)

    def _free_units(self, prop: Property, stay: dict[str, Any], ci: date, co: date, own_id: str | None) -> int:
        """Units of this stay not paid or held by another guest on any of these nights (a live hold or a paid booking)."""
        now = self.bot.clock.now()
        taken: set[str] = set()
        for other in self.bot.repo.list_package_bookings(prop.id):
            if other["stay_id"] != stay["id"] or other["id"] == own_id:
                continue
            if not (other["check_in"] < co.isoformat() and other["check_out"] > ci.isoformat()):
                continue
            if other["status"] == "paid" or package_booking.is_live(other, now):
                taken.update(other.get("units") or [])
        units, _, _ = packages.capacity(stay)
        return max(0, units - len(taken))

    def _units_fit(self, prop: Property, stay: dict[str, Any], ci: date, co: date, adults: int,
                   own_id: str | None) -> str | None:
        """Why this stay cannot take the group on these dates (no unit free, or the group does not fit the free units),
        else None. The capacity rule (min and max adults per unit) is packages.allocate."""
        try:
            free = self._free_units(prop, stay, ci, co, own_id)
            if free < 1:
                return f"no {stay['name']} is free for these dates"
            packages.allocate(adults, free, *packages.capacity(stay)[1:])
        except packages.PackageError as exc:
            return str(exc)
        return None

    def _ask_stay_once(self, enq: Enquiry, fits: list[str], unclear: bool) -> bool:
        """The stay question, asked by code at most twice: once, then once more in a different form only when the AI says
        the guest's reply was unclear (stay_reply_unclear). Never twice in one turn. Returns whether it was sent."""
        if "ask_stay" in self.out.keys:
            return False
        mark = enq.asked.get("stay", 0)
        one = fits[0] if len(fits) == 1 else ""  # one stay free (another is full): that stay is offered, never a choice of one
        if mark == 0:
            text = f"Would you like to go with {one}?" if one else f"Which one do you prefer ?\n{_join(fits, 'or')}"  # owner's words, 2026-12-15
        elif mark == 1 and unclear:
            text = f"Shall we go ahead with {one}?" if one else f"Would you like {' or '.join(fits)}? Just tell me which one."
        else:
            return False  # asked, and the answer was not clear enough to ask again: stop asking for it
        self.out.text("ask_stay", text)
        enq.asked["stay"] = mark + 1
        return True

    def _per_person(self, prop: Property, enq: Enquiry, cur: Enquiry, args: dict[str, Any], ci: date, co: date,
                    adults: int, done: Any) -> dict[str, Any]:
        """A per-person resort (Kanthalloor): the package for the nights, then the stay type the guest picks, then the
        price from the saved configuration (packages.quote). Code sends the package, the stay and the summary. No room is
        asked, checked or held. A change to the details cancels an unpaid package booking made for the old details."""
        bot = self.bot
        doc = packages.doc_of(prop)
        nights = (co - ci).days
        paid = None if enq.companion_of else next((pb for pb in self._paid_packages() if pb["property_id"] == prop.id
                     and pb["check_in"] < co.isoformat() and pb["check_out"] > ci.isoformat()), None)
        if paid is not None and adults != paid["adults"]:  # the same dates, another party: not the same booking
            return done(False, {"per_person": True, "paid_party_differs": True, "paid_adults": paid["adults"], "adults": adults},
                        f"These dates already have a confirmed booking for {paid['adults']} adult(s). Say so in one short line, "
                        "in the guest's language. If they want to add people, they can say so and a separate booking is "
                        "started for the extra people (update_enquiry companion=true). Quote no price and create no link.")
        if paid is not None:  # paid and confirmed by the gateway: no summary, blocks, units or link again
            return done(False, {"per_person": True, "already_paid": True, "booking": paid["id"]},
                        "This stay is already paid and confirmed. Reply only \"Your booking is already confirmed ✅\". "
                        "Send nothing else: no summary, no package details, no link.")
        enq.stay_offered = None  # set again below only while the one free stay waits for the guest's yes
        if nights > 2:  # owner: only 1 Night / 2 Days and 2 Nights / 3 Days exist; the 1-night package is sent (no price)
            return self._per_person_long(prop, enq, doc, nights, done, ci, co, adults, args)
        said = str(args.get("stay_type") or "").strip()
        stay = packages.stay_for(doc, said or cur.stay_type or "")
        names = [s["name"] for s in packages.enabled_stays(doc)]
        if not names:  # no stay type is switched on in the owner's package set: never ask 'Which one do you prefer ?' with no stay
            enq.stay_type, enq.package_confirmed = None, False
            package_booking.alert(bot, prop, "No stay type is switched on for the packages, so the guest could not be asked "
                                             "which stay they want. Switch one on (Active) in the package editor.")
            return done(False, {"per_person": True, "problem": "no stay type is switched on", "stay_types_free": []},
                        "No stay is open for booking on this package right now. Say so in one short line in the guest's "
                        "language and offer other dates. Do not hand off and never name or invent a stay type.")
        if said and stay is None:  # an unclear name never wipes a stay already saved: the saved one stays
            return done(False, {"problem": f"'{said}' is not a stay type here", "stay_types": names},
                        "Ask which stay the guest wants (stay_types) in one short line; never invent one.")
        pkg = packages.package_for(doc, nights)
        if pkg is None:
            enq.stay_type = None
            return done(True, {"per_person": True, "nights": nights, "package": None,
                               "nights_with_a_package": packages.nights_offered(doc)},
                        "No package covers these nights: say so in your own words, offer nights_with_a_package, or call "
                        "talk_to_owner. Invent no package and no price.")
        bbq_kg = _int(args, "bbq_kg", cur.bbq_kg) or 0
        if packages.bbq_offer(doc) is None:  # BBQ is off until the owner saves its limit: never offered, never charged
            bbq_kg = 0
        pb = bot.repo.get_package_booking(cur.package_booking_id) if cur.package_booking_id else None
        # owner, 2026-12-15: only the stays free for these dates and this group are shown. A stay that is not free (the one
        # the guest named, or the other one) is said so by code and the free one is offered in its place
        stays = packages.enabled_stays(doc)
        why = {s["id"]: self._units_fit(prop, s, ci, co, adults, pb["id"] if pb else None) for s in stays}
        free = [s for s in stays if why[s["id"]] is None]
        notice, offer = "", None
        if (stay is not None and len(free) > 1 and not enq.asked.get("stay") and not enq.asked.get("stay_chosen")
                and not enq.companion_of):
            # owner, 2026-12-16: a stay named before or with the dates still gets the package details, every free stay's
            # photos and 'Which one do you prefer ?'; the guest's answer to that question is the stay
            stay = None
        if stay is not None and why.get(stay["id"]) and free and not enq.companion_of:
            notice, stay = f"Sorry, {stay['name']} is not available for your dates.", None
        if stay is None and len(free) == 1:
            full = [s["name"] for s in stays if why[s["id"]]]
            if full and not notice:
                notice = f"Sorry, {_join(full, 'and')} {'is' if len(full) == 1 else 'are'} not available for your dates."
            if notice:
                notice += f" {free[0]['name']} is available."
            if full and not enq.companion_of:  # owner, 2026-12-15: the free one is offered; it goes ahead only after the guest agrees
                offer = free[0]
            else:  # the only stay there is (or a companion's): no question, it goes ahead
                stay = free[0]
        changed = (cur.check_in, cur.check_out, cur.adults, cur.stay_type, cur.bbq_kg) != (
            ci, co, adults, stay and stay["id"], bbq_kg)
        if pb is not None and changed:
            if pb["status"] == "paid":
                return done(False, {"paid_booking_cannot_be_changed": True, "numbers": self._numbers(prop)},
                            "Nothing was changed. Reply that the paid booking cannot be changed here and give the team's "
                            "numbers.")
            package_booking.cancel(bot, pb["id"], bot.clock.now())  # the unpaid booking for the old details is released
            pb = None
            enq.package_booking_id = None
        bbq = packages.bbq_offer(doc)
        facts = {"per_person": True, "nights": nights, "package": pkg["name"], "stay_types": names,
                 "bbq": {"rate_per_kg": bbq[0], "max_kg": bbq[1]} if bbq else None}
        if stay is None:  # owner, 2026-12-15: the package details, each free stay's photos under its name, the question
            enq.bbq_kg, enq.stay_type, enq.package_confirmed = bbq_kg, None, False
            enq.stay_offered = offer["name"] if offer else None
            if not free:
                return done(False, {**facts, "stay_problems": {s["name"]: why[s["id"]] for s in stays if why[s["id"]]},
                                    "stay_types_free": []},
                            "No stay is free for these dates and this group (stay_problems). Say the reason in one short line "
                            "in your own words and offer other dates. Do not hand off unless the guest asks for a person.")
            self._show_package(pkg, doc, enq, prop)
            if notice:
                self.out.text("stay_notice", notice)
            for s in free:
                self._send_stay_photos(s)
            fits = [s["name"] for s in free]
            sent = self._ask_stay_once(enq, fits, bool(args.get("stay_reply_unclear")))
            if offer is not None:  # the other stay is full: the free one waits for the guest's yes (owner, 2026-12-15)
                return done(True, {**facts, "stay_offered": offer["name"], "stay_asked": sent, "stay_types_free": fits},
                            f"Code said the other stay is full and sent {offer['name']}'s photos"
                            + (" and asked whether they want it" if sent else "") + ": reply nothing more about it. The "
                            f"guest agrees (yes / ok / fine) -> update_enquiry(stay_type='{offer['name']}'); a no -> "
                            "offer other dates in one short line.")
            note = ("The package details, each stay's photos and the question 'Which one do you prefer ?' (only the stays "
                    "free for these dates) were sent by code: reply nothing more about them.") if sent else (
                    "The stay question was already asked (by code, earlier): do not ask it again in any words, not even as "
                    "'please pick a stay'. Reply in one short line to what the guest said, or say nothing about the stay.")
            return done(True, {**facts, "stay_asked": sent, "stay_types_free": fits}, note)
        if enq.companion_of:  # the paid unit first: room in it for the companion means ask join or separate, once
            paid_pb = bot.repo.get_package_booking(enq.companion_of)
            room = self._paid_room(paid_pb, stay) if paid_pb else 0
            if room >= 1 and not args.get("companion_separate"):
                enq.stay_type = stay["id"]
                return done(False, {**facts, "stay": stay["name"], "paid_unit_room": room, "adults": adults},
                            "The paid unit still has room for the companion. Ask in one short line whether they join that "
                            "unit or take a separate unit. Quote no price yet and create no payment link.")
        # flow step 4: units free for these dates and the group fits them (a block asks the AI once, with the reason)
        problem = self._units_fit(prop, stay, ci, co, adults, pb["id"] if pb else None)
        if problem:
            enq.stay_type, enq.package_confirmed = None, False
            others = [s["name"] for s in packages.enabled_stays(doc)
                      if s["id"] != stay["id"] and self._units_fit(prop, s, ci, co, adults, None) is None]
            return done(False, {**facts, "stay": stay["name"], "stay_problem": problem, "stay_types_free": others,
                                "adults": adults},
                        "This stay cannot be booked for these dates (stay_problem). Say so in one short line in your own "
                        "words. Offer stay_types_free only when it is not empty, and ask which stay they want. Never price "
                        "a stay that is not in stay_types_free.")
        try:
            q = packages.quote(doc, prop, pkg, stay, adults, bbq_kg)  # it must be priceable before the name is asked
        except packages.PackageError as exc:
            enq.package_confirmed = False
            from app.resort.agent import alerts  # technical: the developer gets the exact error
            alerts.dev_alert(bot, exc)
            package_booking.alert(bot, prop, f"Package price or stock not configured: {exc}")
            return done(False, {**facts, "problem": "this package cannot be priced or held yet", "team_alerted": True},
                        "Tell the guest in their language that the team will confirm the price and the availability with "
                        "them; never give an amount.")
        enq.bbq_kg, enq.stay_type, enq.stay_offered = bbq_kg, stay["id"], None
        if changed:
            enq.package_confirmed = False
        # owner, 2026-12-15: the package details (once per package), the stay's photos not sent yet, then ONLY the name /
        # mobile ask (never a 'yes'); the glimpse of the enquiry and the payment link follow them (confirm_package)
        self._show_package(pkg, doc, enq, prop)
        if notice:
            self.out.text("stay_notice", notice)
        self._send_stay_photos(stay)
        if changed and not enq.contact and not enq.package_confirmed:
            self.out.text("ask_contact", t("ask_contact", I18N_LANG.get(enq.language, "en")))
        if pb is not None:  # the package booking made for these details: its payment state drives next_step
            enq.package_booking_id = pb["id"]
            enq.booking_id, enq.link_open = pb["id"], pb["status"] == "hold"
            enq.paid = pb["status"] == "paid"
        # no amount in the facts: the glimpse with the amounts comes with the payment link (confirm_package)
        return done(True, {**facts, "stay": stay["name"], "bbq_kg": q["bbq_kg"], "adults": adults,
                           "confirmed": enq.package_confirmed},
                    "The stay's photos and the name / mobile ask were sent by code. Never ask for a yes or to confirm and "
                    "say no amount: the glimpse of the enquiry (with the amounts) is sent by code with the payment link. "
                    "Name and mobile number given -> confirm_package at once (it sends the glimpse and the payment link); "
                    "not given -> ask only for them in one short line, unless code just asked (ask_contact in sent).")

    def _per_person_long(self, prop: Property, enq: Enquiry, doc: dict[str, Any], nights: int, done: Any,
                         ci: date, co: date, adults: int, args: dict[str, Any]) -> dict[str, Any]:
        """More than 2 nights: no package is sent (a stay of 3+ nights is not 1 Night or 2 Nights). The AI tells the guest
        which packages the resort has (packages_offered, from the dashboard), then the stay question goes by code, with only
        the stays free for these dates and this group. No stay is priced or held here."""
        enq.stay_type, enq.package_confirmed = None, False
        offered = [p["name"] for p in packages.enabled_packages(doc)]
        names = [s["name"] for s in packages.enabled_stays(doc)]
        fits = [s["name"] for s in packages.enabled_stays(doc) if self._units_fit(prop, s, ci, co, adults, None) is None]
        facts = {"per_person": True, "nights": nights, "more_than_two_nights": True, "packages_offered": offered,
                 "stay_types": names, "stay_types_free": fits}
        if not offered or not fits:
            return done(True, facts, "No package or stay is open for these nights and this group. Say so in one short line "
                                     "in the guest's language and offer other dates. Do not hand off.")
        self._ask_stay_once(enq, fits, bool(args.get("stay_reply_unclear")))
        return done(True, {**facts, "stay_asked": True},
                    "Say in one short line that the resort has the packages_offered packages and that the stay question follows. Quote no price and send no package text: code sends the stay "
                    "question.")

    def confirm_package(self, args: dict[str, Any]) -> dict[str, Any]:
        """One guest's confirmation at a time: the per-guest lock makes a second 'yes' wait for the first, then see its
        booking and resend its open link instead of making another one."""
        with self.bot._guest_lock(self.phone):  # re-entrant: the agent's turn may already hold it
            return self._confirm_package(args)

    def _confirm_package(self, args: dict[str, Any]) -> dict[str, Any]:
        """The guest gave their name and mobile number: hold the units, create the package booking, make the Cashfree link
        for the advance and send the glimpse of the enquiry and the link. An unpaid booking whose link ran out is renewed
        (the same booking). Nothing is confirmed here: only the signed payment event confirms
        (package_booking.handle_event)."""
        bot, phone = self.bot, self.phone
        start = len(self.out.keys)
        enq = Enquiry.load(bot.repo, phone)
        lang = I18N_LANG.get(enq.language, "en")
        prop = bot.repo.get_property(enq.place) if enq.place else None
        doc = packages.doc_of(prop) if prop is not None else None
        pkg = packages.package_for(doc, enq.nights or 0) if doc is not None and enq.nights else None
        stay = packages.stay_for(doc, enq.stay_type or "") if doc is not None and enq.stay_type else None
        if not (enq.per_person and pkg and stay and enq.adults and enq.check_in and enq.check_out):
            return self._result(False, {"problem": "the package summary is not complete yet"}, start, enq,
                                "Follow next_step; confirm nothing.")
        now = bot.clock.now()
        pb = bot.repo.get_package_booking(enq.package_booking_id) if enq.package_booking_id else None
        if pb is not None and pb["status"] == "paid":
            enq.paid, enq.booking_id, enq.link_open = True, pb["id"], False
            enq.save(bot.repo, phone)
            return self._result(True, {"paid": True}, start, enq, "The booking is already paid and confirmed: say so.")
        name = (pb["guest_name"] if pb else "") or str(args.get("guest_name") or "").strip()[:80]
        raw = str(args.get("mobile") or "").strip()
        same = raw.lower() in ("same", "this", "this number", "same number", "whatsapp", "same no", "this no")
        # the booking is keyed by the chat's own number (phone); the mobile is kept as the contact number only
        # the mobile given in THIS message wins; 'same' is the chat's number; only when none is given is the saved one kept
        if same:
            mobile = phone
        elif raw:
            mobile = try_normalize_phone(raw) or ""
        else:
            mobile = (pb.get("contact_mobile") or pb["phone"]) if pb else ""
        if not name or not mobile:  # the same guest's booking keeps its name and number; a new one needs both
            return self._result(False, {"missing": [k for k, v in (("name", name), ("mobile", mobile)) if not v]},
                                start, enq, "Ask the guest for their name and mobile number in one short line, then "
                                            "call confirm_package again with them.")
        try:
            # Under the guest's database lease (package_booking.confirm): an open booking for these dates is renewed or
            # its open link sent again; otherwise a new hold and link. Nothing is confirmed here.
            pb, reused = package_booking.confirm(bot, prop, pkg, stay, phone=phone, guest_name=name,
                                                 companion_of=enq.companion_key(),
                                                 check_in=enq.check_in, check_out=enq.check_out, adults=enq.adults,
                                                 bbq_kg=enq.bbq_kg or 0, now=now, contact=mobile)
        except LeaseBusy:
            package_booking.alert(bot, prop, f"A confirmation for {name} ({mobile}) was already being prepared when they "
                                             f"said yes again. Check the booking in the dashboard.")
            return self._result(False, {"problem": "a request for this booking is still in progress", "team_alerted": True},
                                start, enq, "Tell the guest in one short line that the payment link is being prepared and "
                                            "will be sent shortly; quote no link and no amount.")
        except package_booking.RenewalBlocked:  # the team was alerted by package_booking; nothing changed, no link
            return self._result(False, {"problem": "the payment could not be checked", "team_alerted": True}, start, enq,
                                "Tell the guest in one short line that the team will confirm the booking and send the "
                                "payment link shortly; quote no link and no amount.")
        except packages.PackageError as exc:
            package_booking.alert(bot, prop, f"Package booking not possible: {exc}")
            return self._result(False, {"problem": "this booking cannot be made right now", "team_alerted": True}, start,
                                enq, "Tell the guest the team will confirm the dates and the price with them shortly; quote "
                                     "no amount and no payment link.")
        except SoldOut:
            package_booking.alert(bot, prop, "Package units are not free for the requested dates.")
            return self._result(False, {"problem": "not enough units are free for these dates", "team_alerted": True},
                                start, enq, "Tell the guest these units are not free for these dates and offer other dates.")
        except DuplicatePackageBooking:
            package_booking.alert(bot, prop, "A duplicate package booking for the same guest and dates was refused.")
            return self._result(False, {"problem": "an open booking for these dates exists", "team_alerted": True}, start,
                                enq, "Tell the guest the team will confirm their booking shortly; quote no link.")
        except PaymentError as exc:  # includes "Cashfree is not configured": no booking row was made, no link is quoted
            from app.resort.agent import alerts  # technical: the developer gets the exact error
            alerts.dev_alert(bot, exc)
            package_booking.alert(bot, prop, "A package payment link could not be created.")
            return self._result(False, {"problem": "the payment link could not be created", "team_alerted": True}, start,
                                enq, "Tell the guest the team will send the payment link shortly; no link is quoted.")
        if pb["status"] == "paid":  # the old link was paid meanwhile: confirmed, no new link
            enq.paid, enq.booking_id, enq.link_open = True, pb["id"], False
            enq.save(bot.repo, phone)
            return self._result(True, {"paid": True}, start, enq,
                                "The payment was received and the booking is confirmed: say so in one short line. No link.")
        enq.package_booking_id, enq.booking_id, enq.link_open = pb["id"], pb["id"], True
        enq.package_confirmed = True
        enq.save(bot.repo, phone)
        # owner, 2026-12-15: the glimpse of the enquiry (the room layout of his sample: the mobile, no name line), then the
        # link; its amounts are the booking's own, so they match the link
        self.out.text("pkg_summary", packages.summary_text(
            pkg, stay, pb, enq.check_in, enq.check_out, mobile=fmt_mobile(pb.get("contact_mobile") or pb["phone"]),
            units=len(pb.get("units") or []) or None))
        self.out.text("pay", t("pay", "en", id=pb["id"], minutes=bot.config.hold_minutes, advance=f"{pb['advance']:,}",
                               url=pb["payment_link_url"]))
        if not reused:  # the same link sent again is not a new booking: the team is told once
            package_booking.alert(bot, prop, f"Package booking {pb['id']}: {pkg['name']} with {stay['name']}, "
                                             f"{enq.check_in:%d %b} to {enq.check_out:%d %b}, {enq.adults} adults, total "
                                             f"{pb['total']:,}, advance {pb['advance']:,}", pb["id"])
        return self._result(True, {"payment_link_sent": True, "total": pb["total"], "advance": pb["advance"],
                                   "balance": pb["balance"]}, start, enq,
                            "The payment link and the amounts were sent by code. Reply in one short line that the link is "
                            "above; do not repeat amounts.")

    def _stay_photos(self, enq: Enquiry, prop: Property, parts: list[dict[str, Any]], mixed: bool,
                     price: dict[str, Any], first_time: bool, shown: list[str] | None = None) -> None:
        """The owner's order after a room check (rule 2): the glimpse, the general photos not sent yet, then FOR EACH
        offered room its label and photos. Only the room photos when just the persons or rooms changed on the same
        dates. A label the last check (`shown`) or this conversation already sent goes again only with new photos; the
        labels are kept in enq.checked["labels"]."""
        shown = list(shown or [])
        sent = pp.sent_refs(self.bot, self.phone, self.out)
        if first_time:
            if prop.intro and enq.intro_sent != prop.id:
                nights = (enq.check_out - enq.check_in).days
                per = price.get("per_room_per_night") or round(price["total"] / max(1, nights * sum(p["rooms"] for p in parts)))
                self.out.text("glimpse", prop.intro.replace("{price}", _money(per)).replace("{room}", parts[0]["rt"].name))
                enq.intro_sent = prop.id
            if general := pp.general_photos(prop, sent, self.bot):
                self.out.photos(f"photos:{len(general)}", general)
                sent |= set(general)
        for part in parts:  # FOR EACH offered room: its label (even with no photo), then its photos (fix round 3)
            for label, refs in pp.offered_sets(self.bot, part["rt"], enq, part["rooms"], sent, self.phone):
                if not refs and (label in shown or pp.already_said(self.bot, self.phone, self.out, label)):
                    continue  # this room was labelled already and no new photo follows (a re-check of the same rooms)
                self.out.text("room_label", label)
                shown.append(label)
                if refs:
                    self.out.photos(f"photos:{len(refs)}", refs)
                    sent |= set(refs)
        enq.checked = {**(enq.checked or {}), "labels": shown}

    # ------------------------------------------------------------------ send_photos

    def _photos(self, enq: Enquiry, prop: Property, kind: str, room_type: str, lang: str) -> dict[str, Any]:
        """Queue the photos the owner's rules give for this kind, or the owner's text when there is nothing to send. A
        `problem` key in the facts means the AI named a room that does not exist."""
        bot, phone = self.bot, self.phone
        sent = pp.sent_refs(bot, phone, self.out)
        plan = pp.plan(bot, enq, prop, kind, room_type, sent, phone)
        if plan.problem == "unknown_room":
            return {"problem": f"there is no room type '{room_type}'; the room types are in the FACTS"}
        if plan.problem == "photos_sent" and not sent:
            return {"photos": 0, "info": "no photo has been uploaded for this resort yet"}
        if plan.problem:  # photos_sent | no_other_room | room_not_free | other_free
            if plan.problem == "other_free":
                self._send_free(plan.room, lang)
            return {"photos": 0, **PHOTO_PROBLEMS[plan.problem](plan.room)}
        facts: dict[str, Any] = {}
        if plan.also_free and plan.steps and plan.steps[0][0] is not None:  # another free room: shown, never switched
            facts["also_free_for_your_dates"] = plan.steps[0][0].name
            self._send_free(plan.steps[0][0].name, lang)
        count = pp.queue_steps(self.out, plan.steps, bot, enq, phone)
        return {**facts, "photos": count, "kind": kind, "rooms": [rt.name for rt, _ in plan.steps if rt is not None]}

    def _send_free(self, room: str, lang: str) -> None:
        """'Yes, X is also free for your dates.' before its label and photos: a code-checked fact, so code says it."""
        self.out.text("also_free", t("also_free", lang, room=room))

    def _glimpses(self, enq: Enquiry, prop: Property, lang: str) -> dict[str, Any]:
        """Room-based resort, no dates yet (owner, 2026-12-11): the resort's common glimpses (not sent yet), then one
        random photo of each room type. Availability is checked only once the guest gives dates."""
        bot, phone = self.bot, self.phone
        sent = pp.sent_refs(bot, phone, self.out)
        steps: list[tuple[RoomType | None, list[str]]] = []
        if general := pp.general_photos(prop, sent, bot):
            steps.append((None, general))
        taken = set(sent) | set(general)
        for rt in bot.repo.list_room_types(prop.id):
            pool = [r for r in pp.room_refs(bot, rt, enq, 1, phone) if r not in taken]
            if pool:
                pick = random.choice(pool)
                taken.add(pick)
                steps.append((rt, [pick]))
        count = pp.queue_steps(self.out, steps, bot, enq, phone)
        return {"photos": count, "glimpses": True, "rooms": [rt.name for rt, _ in steps if rt is not None]}

    def _stay_samples(self, prop: Property, stay_name: str) -> dict[str, Any]:
        """Per-person resort, no dates yet (owner, 2026-12-13). A stay the guest asked about (e.g. tents): its first
        SAMPLE_STAY_PHOTOS photos not sent yet, in the dashboard's order, picked by photo id (never by looking at the
        image); no other stay's photos. No stay named: the resort's glimpse photos, then one photo of each stay."""
        doc = packages.doc_of(prop)
        sent = pp.sent_refs(self.bot, self.phone, self.out)
        if stay_name:
            stay = packages.stay_for(doc, stay_name)
            if stay is None:
                return {"problem": f"there is no stay '{stay_name}'; the stays are in PACKAGE KNOWLEDGE"}
            refs = [r for r in packages.photo_refs_of(stay) if r not in sent][:SAMPLE_STAY_PHOTOS]
            if refs:
                self.out.text("stay_label", f"*{stay['name']}*")
                self.out.photos(f"photos:{len(refs)}", refs)
            return {"photos": len(refs), "stays": [stay["name"]], **_nothing_new(refs, packages.photo_refs_of(stay))}
        count, shown = 0, []
        taken = set(sent)
        if glimpse := [r for r in [*prop.photo_urls, *(p["ref"] for p in doc["common_photos"])] if r not in taken]:
            self.out.photos(f"photos:{len(glimpse)}", glimpse)
            taken |= set(glimpse)
            count += len(glimpse)
        for stay in packages.enabled_stays(doc):
            pick = next((r for r in packages.photo_refs_of(stay) if r not in taken), None)
            if pick:
                self.out.text(f"stay_label:{stay['id']}", f"*{stay['name']}*")
                self.out.photos("photos:1", [pick])
                taken.add(pick)
                count += 1
                shown.append(stay["name"])
        uploaded = [*prop.photo_urls, *(p["ref"] for p in doc["common_photos"]),
                    *(r for s in packages.enabled_stays(doc) for r in packages.photo_refs_of(s))]
        return {"photos": count, "glimpses": True, "stays": shown, **_nothing_new([1] * count, uploaded)}

    def send_photos(self, args: dict[str, Any]) -> dict[str, Any]:
        bot, phone, repo = self.bot, self.phone, self.bot.repo
        start = len(self.out.keys)
        enq = Enquiry.load(repo, phone)
        style = _style(args, enq.language, self.guest_text or "")
        lang = I18N_LANG[style]
        enq.language = style
        kind, room_type = str(args.get("kind") or "default"), str(args.get("room_type") or "").strip()
        if kind not in pp.KINDS:
            return self._result(False, {"problem": f"kind must be one of {', '.join(pp.KINDS)}"}, start, enq,
                                "Call again with a valid kind.")
        held = bot._open_hold(phone)
        if held:  # the payment link is out: that is the booking step (nothing is asked again after the photos)
            enq.booking_id, enq.link_open = held[0].id, True
        enq.started = True
        prop = repo.get_property(enq.place) if enq.place else None
        if prop is None and held:
            prop = repo.get_property(held[0].property_id)
        if prop is None or not prop.active:
            if (prop := self._only_resort()) is not None:  # one resort only: never the location question
                enq.place = prop.id
        purpose, insist = str(args.get("purpose") or "consider"), bool(args.get("insist"))
        if prop is None or not prop.active:  # no resort yet: the location question first, the request is kept (rule 6)
            enq.photo_wish = {"kind": kind, "room_type": room_type, "insist": insist}
            enq.save(repo, phone)
            return self._result(True, {"photos": 0, "missing": ["place"], "towns": towns_or(bot)}, start, enq,
                                "Ask which location with reply(); the photos follow once the guest names the resort.")
        view = Enquiry(place=enq.place, room_picks=enq.room_picks, language=enq.language)  # photos with no dates
        note = SENT_NOTE
        dated = bool(enq.check_in and enq.check_out)
        if prop.pricing == PER_PERSON:
            # a per-person resort's photos are its stays' (owner, 2026-12-13): the stay named, else the glimpses and one
            # photo of each stay. Never an availability check, with or without dates, paid or not (live, 2026-12-15: with
            # dates the request went to the room-type plan, "no room type 'A-Frame'", and no photo went out)
            facts = {**self._stay_samples(prop, room_type if kind == "room_type" else ""), "availability_checked": False}
            if not dated:
                facts["dates_missing"] = True
            if "problem" in facts:
                note = "Call again with a stay from PACKAGE KNOWLEDGE."
            elif facts["photos"]:
                note = PHOTOS_ONLY_NOTE if dated else GLIMPSE_NOTE
            else:
                note = "" if dated else "Availability was NOT checked; ask once for their dates and number of adults."
        elif enq.paid or self._paid_stay(enq):
            # after payment photos are still always allowed: planned without dates, so the guest's own paid booking
            # never makes their room look 'not free' (fix round 4)
            facts = self._photos(view, prop, kind, room_type, lang)
        elif not dated:
            # owner, 2026-12-13 (replaces 2026-11-26 "no dates -> the form first"): photos go at once, never an
            # availability check; only the room / stay the guest asked about, else the glimpses and one photo of each
            # room type / stay. The reply then asks for the dates (GLIMPSE_NOTE).
            named = room_type if kind == "room_type" else ""
            if named or kind in ("resort", "more"):  # only what they asked for: that room, the resort, the next ones
                facts = self._photos(view, prop, kind, named, lang)
            else:
                facts = self._glimpses(view, prop, lang)
                if not facts["photos"]:  # glimpses all sent / nothing uploaded: the owner's 'already sent' facts
                    facts = self._photos(view, prop, kind, room_type, lang)
            facts = {**facts, "dates_missing": True, "availability_checked": False}
            if "problem" in facts:
                note = "Call again with a room type or stay from FACTS."
            elif facts.get("photos"):
                note = GLIMPSE_NOTE
            else:
                note = SENT_NOTE + " Availability was NOT checked; ask once for their dates and number of adults."
        elif purpose == "see":  # dates known, they only want to look: no availability check
            facts = {**self._photos(view, prop, kind, room_type, lang), "availability_checked": False}
            note = PHOTOS_ONLY_NOTE
        else:  # consider: another room / switching / is it free, on THEIR dates (their own hold is not counted)
            facts = self._photos(enq, prop, kind, room_type, lang)
        if "problem" not in facts and not facts.get("photos"):
            note = f"{NO_PHOTO_NOTE} {note}".strip()
        enq.save(repo, phone)
        return self._result("problem" not in facts, facts, start, enq, note)

    def _package_bookings(self) -> list[dict[str, Any]]:
        """This chat's package bookings (all properties), keyed by the chat's number."""
        return [pb for prop in self.bot.repo.list_properties(active_only=False)
                for pb in self.bot.repo.list_package_bookings(prop.id) if pb["phone"] == self.phone]

    def _package_holds(self) -> list[dict[str, Any]]:
        return [pb for pb in self._package_bookings() if pb["status"] == "hold" and pb.get("payment_link_id")]

    def _paid_packages(self) -> list[dict[str, Any]]:
        return [pb for pb in self._package_bookings() if pb["status"] == "paid"]

    def _paid_stay(self, enq: Enquiry) -> bool:
        """The guest has a PAID booking for the enquiry's dates (or any upcoming one when no dates are known)."""
        today = self.bot._today()
        for b in self.bot.repo.list_bookings(phone=self.phone, limit=10):
            if b.status == "paid" and b.check_out >= today and (
                    not enq.check_in or (b.check_in < (enq.check_out or enq.check_in) and b.check_out > enq.check_in)
                    or b.check_in == enq.check_in):
                return True
        return False

    def _relink(self, enq: Enquiry, prop: Property, bk: dict[str, Any], parts: list[dict[str, Any]], mix: Any,
                held: list[Any], lang: str, facts: dict[str, Any], start: int,
                contact: dict[str, Any] | None = None) -> dict[str, Any]:
        """The stay changed after the payment link went out: a new booking and link are made and the old one is closed
        (close_old_holds); the name and mobile come from the held booking, or from `contact` when the old link was already
        closed (a layout change that waited for the extra-bed answer)."""
        bot = self.bot
        stay = {"guest_name": contact["name"], "mobile": contact["mobile"]} if contact else (bot._held_stay(self.phone) or {})
        guest = bot.repo.get_guest(self.phone)
        name = stay.get("guest_name") or (guest.name if guest else "")
        ctx, made, failure = self._make_booking(enq, prop, bk, parts, mix, lang, name, stay.get("mobile") or "same", start,
                                                early=enq.early_checkin)
        if failure is not None:
            return failure
        self._retire({b.id for b in held} | set((contact or {}).get("old_ids") or []), made["booking_id"])
        self.out.text("summary", ctx.summary_message)
        self.out.text("pay", ctx.pay_message)
        self._big_group_booked_alert(made["booking_id"])
        enq.booking_id, enq.link_open, enq.contact = made["booking_id"], True, None
        enq.save(bot.repo, self.phone)
        return self._result(True, {**facts, "booking_updated": True, "old_link_closed": True,
                                   "new_summary_and_link_sent": True}, start, enq,
                            "The new summary and payment link went by themselves. Say one short line, e.g. \"Done, "
                            "I've updated your booking.\" Never repeat amounts.")

    def _retire(self, old_ids: set[str], new_id: str) -> None:
        """Owner, 2026-11-26: the unpaid booking a change replaced is CANCELLED (never active on the dashboard, its rooms
        free on the calendar) and names the booking that replaced it. A paid booking is never touched."""
        bot = self.bot
        for bid in old_ids:
            b = bot.repo.get_booking(bid)
            if b is None or b.id == new_id or b.status not in ("hold", "expired"):
                continue
            if b.status == "hold" and b.payment_link_id:
                try:
                    bot.payments.cancel_link(b.payment_link_id)
                except Exception as exc:  # a link that cannot be closed must never stop the change
                    log.warning("Could not close the old link of %s: %s", b.id, exc)
            b.status = "cancelled"
            b.notes = ((b.notes or "").replace("[replaced by a newer booking]", "").strip()
                       + f" [replaced by {new_id}]").strip()
            bot.repo.save_booking(b)

    def _make_booking(self, enq: Enquiry, prop: Property, bk: dict[str, Any], parts: list[dict[str, Any]], mix: Any,
                      lang: str, name: str, mobile: str, start: int, early: bool = False
                      ) -> tuple[_Turn, dict[str, Any], dict[str, Any] | None]:
        """The existing prepare / create code makes the booking and the payment link. The turn is quiet: nothing is read
        from the old chat log and nothing is sent past the outbox; the guest's texts and the staff alert come back through
        it. Returns (turn, result, a failure result for the AI or None)."""
        bot = self.bot
        if mix:
            bk["mix"] = [{"room_type_id": p["rt"].id, "rooms": p["rooms"], "beds": p["beds"], "total": p["total"],
                          "advance": p["advance"], "adults": p["adults"]} for p in parts]  # _create_mix prices each part
        scratch = {"lang": lang, "style": enq.language, "turn": 1, "bk": bk, "property_id": prop.id}
        ctx = _Turn(self.phone, scratch, text="", quiet=True)
        beds = sum(p["beds"] for p in parts)
        prep = bot._tool_prepare(ctx, {"rooms": sum(p["rooms"] for p in parts), **({"extra_beds": beds} if beds else {}),
                                       **({"early_checkin": True} if early else {})})
        if "error" in prep:
            self._queue_quiet(ctx, lang, prop)  # e.g. the last rooms were just taken: the owner's text
            enq.save(bot.repo, self.phone)
            return ctx, prep, self._result(False, {"problem": prep["error"]}, start, enq, "Tell the guest nothing invented.")
        made = bot._tool_create(ctx, {"guest_name": name, "mobile": mobile})
        if "error" in made or ctx.handed_off:
            self._queue_quiet(ctx, lang, prop)  # the sold-out text, or the owner's numbers when the link could not be made
            enq.save(bot.repo, self.phone)
            note = ("The link could not be made and the team is alerted: give the guest the team's numbers with "
                    "reply(). Do not promise anything." if ctx.handed_off else
                    "Ask the guest for the missing detail with reply(). Do not guess it.")
            return ctx, made, self._result(False, {"problem": made.get("error", "the payment link could not be made"),
                                                   "numbers": self._numbers(prop)}, start, enq, note)
        # owner, 2026-11-26: ONE open hold per guest. The new stay (all its parts) stays; every other unpaid booking of
        # this guest is cancelled as replaced, its link closed and its rooms freed (paid bookings never touched)
        if (new := bot.repo.get_booking(made["booking_id"])) is not None:
            holds.keep_newest(bot, self.phone, {b.id for b in bot.repo.list_group(new)})
        return ctx, made, None

    def _staff(self, reason: str, property_id: str | None, lang: str) -> None:
        """A short summary for the team, through the outbox (a dry run only records it)."""
        text = self.bot.handoff_summary(self.phone, {"lang": lang}, reason)
        self.out.staff("staff:alert", text, self.bot.staff_numbers(property_id))

    def _queue_quiet(self, ctx: _Turn, lang: str, prop: Property | None = None) -> None:
        """What the existing prepare / create code left in a quiet turn: only its staff alerts go (the guest's texts
        become the failure result's facts; the AI tells the guest)."""
        for reason in ctx.staff:
            self._staff(reason, prop.id if prop else None, lang)

    # ------------------------------------------------------------------ compare_rooms

    def compare_rooms(self, args: dict[str, Any]) -> dict[str, Any]:
        """Owner, 2026-11-26: a cheaper room. Every room type free for the same stay, with its total from the dashboard
        rates now, cheapest first. Only an answer: the Enquiry, the booking and the link are never changed."""
        bot, phone, repo = self.bot, self.phone, self.bot.repo
        start = len(self.out.keys)
        enq = Enquiry.load(repo, phone)
        style = _style(args, enq.language, self.guest_text or "")
        held = bot._held_stay(phone)
        if enq.place and enq.check_in and enq.check_out and enq.adults:
            prop = repo.get_property(enq.place)
            ci, co, adults, wanted, early = enq.check_in, enq.check_out, enq.adults, enq.rooms or 0, enq.early_checkin
            beds = enq.extra_beds
            current = (enq.checked or {}).get("pref") or ""
        elif held:  # the payment link is out: its stay is what we know
            prop = repo.get_property(held["property_id"])
            ci, co = date.fromisoformat(held["check_in"]), date.fromisoformat(held["check_out"])
            adults, wanted = held["adults"], int(held.get("rooms") or 0)
            early = any("Early check-in" in (b.notes or "") for b in bot._open_hold(phone))
            beds = sum(_beds_on(b) for b in bot._open_hold(phone))
            current = ""
        else:  # no stay yet: the price form first, then compare
            result = self.update_enquiry({"language": style, "reason": "price"})
            result["sent"] = self.out.keys[start:]
            return result
        if prop is None:
            return self._result(False, {"problem": "unknown resort"}, start, enq, "Call update_enquiry first.")
        if held and held.get("room_type_ids"):
            current = held["room_type_ids"][0]
        bk = {"property_id": prop.id, "check_in": ci.isoformat(), "check_out": co.isoformat(), "adults": adults,
              "children": 0, "rooms": wanted, "own": phone}
        if not current:
            parts0, _ = self._plan(prop, bk, wanted)
            current = parts0[0]["rt"].id if parts0 else ""
        options = []
        for rt, counts in bot._fits(prop, bk):
            parts = [{"rt": rt, "rooms": counts[0], "beds": 0}]
            self._apply_beds(parts, beds if prop.extra_bed_rate else 0)
            price = self._price_of(prop, parts, ci, co, early, bk["adults"])
            options.append({"room_type": rt.name, "rooms": counts[0], "extra_beds": parts[0]["beds"],
                            "total": price["total"], "current": rt.id == current})
        options.sort(key=lambda o: o["total"])
        facts: dict[str, Any] = {"dates": av.fmt_range(ci, co), "adults": adults, "free_rooms": options}
        mine = next((o for o in options if o["current"]), None)
        if mine is not None and options and options[0]["current"]:
            facts["already_cheapest"] = True
        cheaper = [o for o in options if mine is not None and o["total"] < mine["total"]]
        facts["cheaper_options"] = cheaper[:2] if mine is not None else options[:2]
        return self._result(True, facts, start, enq,
                            "Only an answer: nothing is changed. Name at most 2 cheaper free options with their total "
                            "from facts and ask if they want to change; already_cheapest → 'You already have our most "
                            "affordable room for these dates.' A pick → update_enquiry with room_picks.")

    # ------------------------------------------------------------------ get_price

    def add_ons(self, args: dict[str, Any]) -> dict[str, Any]:
        """The enabled items of the owner's "Add-ons" section in the package editor (e.g. Jeep Safari), exactly as saved.
        Facts only: nothing is added to the package total and nothing is booked."""
        bot, phone = self.bot, self.phone
        start = len(self.out.keys)
        enq = Enquiry.load(bot.repo, phone)
        prop = bot.repo.get_property(enq.place) if enq.place else None
        doc = packages.doc_of(prop) if prop is not None else None
        items = [{"name": f["label"], "value": f["value"], "description": f.get("description", "")}
                 for sec in (doc or {}).get("sections", []) if sec.get("enabled") and sec["title"].strip().lower() == "add-ons"
                 for f in sec.get("fields", []) if f.get("enabled") and f.get("value")]
        jeep = (doc or {}).get("jeep") or {}  # Jeep Safari: the stored rate per jeep and the people it holds
        facts: dict[str, Any] = {"add_ons": items}
        if jeep.get("enabled") and jeep.get("rate") and jeep.get("capacity"):
            facts["jeep_safari"] = {"rate_per_jeep": jeep["rate"], "people_per_jeep": jeep["capacity"]}
        if not items and "jeep_safari" not in facts:
            return self._result(False, {"problem": "no add-ons saved"}, start, enq, "Say no add-on is offered.")
        return self._result(True, facts, start, enq,
                            "Quote the owner's value exactly, and the jeep_safari rate and capacity when they are in facts. "
                            "An add-on is not part of the package total.")

    def _per_person_price(self, prop: Property, enq: Enquiry, start: int) -> dict[str, Any]:
        """The package price from the stored per-person rates, for the stay the guest chose, or both stays when none is
        chosen. Only the rate per person is given until the glimpse (the stay summary) has been sent; then the total
        (rate x adults) is listed too. No room, unit or availability check runs here."""
        doc = packages.doc_of(prop)
        nights = (enq.check_out - enq.check_in).days
        pkg = packages.package_for(doc, nights) if nights <= 2 else None
        if pkg is None:
            return self._result(True, {"per_person": True, "nights": nights,
                                       "nights_with_a_package": packages.nights_offered(doc)}, start, enq,
                                "No package covers these nights: offer nights_with_a_package in one line. Quote no price.")
        glimpse = bool(enq.package_confirmed)  # the glimpse (with the total) goes with the payment link (owner, 2026-12-15)
        stays = [s for s in packages.enabled_stays(doc) if not enq.stay_type or s["id"] == enq.stay_type]
        rows = []
        for stay in stays:
            try:
                rate = packages.rate_for(pkg, stay)
            except packages.PackageError:
                continue  # no rate saved for this stay: it is not quoted
            row: dict[str, Any] = {"stay": stay["name"], "rate_per_person": rate}
            if glimpse:
                row["total"] = rate * enq.adults  # rate x adults, only after the glimpse
            rows.append(row)
        return self._result(True, {"per_person": True, "package": pkg["name"], "nights": nights, "adults": enq.adults,
                                   "prices": rows, "total_shown": glimpse}, start, enq,
                            "Quote only the amounts in prices: the rate per person for each stay, and the total only where "
                            "a total is listed. Say 'per person'. Do not check or mention availability.")

    def get_price(self, args: dict[str, Any]) -> dict[str, Any]:
        """The price of the known stay (or the stay on the open payment link) from the dashboard rates now. It only
        answers: the Enquiry, the booking and the payment link are never changed, and the room is never switched."""
        bot, phone = self.bot, self.phone
        repo = bot.repo
        start = len(self.out.keys)
        enq = Enquiry.load(repo, phone)
        style = _style(args, enq.language, self.guest_text or "")
        lang = I18N_LANG[style]
        held = bot._held_stay(phone)
        if (paid := self._paid_no_enquiry(enq)) is not None:
            # owner, 2026-11-26: after the confirmation the stay is the PAID booking: never priced again as a new stay
            return self._result(True, {"paid_booking": True, "dates": av.fmt_range(paid.check_in, paid.check_out),
                                       "total": paid.total, "paid": paid.paid_amount,
                                       "balance_at_property": paid.balance}, start, enq,
                                "The booking is PAID. A balance question → \"The balance of ₹{balance_at_property} is "
                                "paid at the property during check-in.\" Never ask for the advance or a payment link. "
                                "A price for OTHER dates → update_enquiry with that new stay, then get_price again.")
        if enq.place and enq.check_in and enq.check_out and enq.adults and (
                pp_prop := repo.get_property(enq.place)) is not None and pp_prop.pricing == PER_PERSON:
            # a per-person resort (packages): the price is the stored rate, never a room or unit check
            return self._per_person_price(pp_prop, enq, start)
        if enq.place and enq.check_in and enq.check_out and enq.adults:
            prop = repo.get_property(enq.place)
            ci, co, adults, children = enq.check_in, enq.check_out, enq.adults, 0
            wanted, pref, early = enq.rooms or 0, "", enq.early_checkin
            if len({p.get("room_type") for p in enq.room_picks}) == 1:
                rt0 = self._room(repo.list_room_types(prop.id), enq.room_picks[0]["room_type"]) if prop else None
                pref = rt0.id if rt0 else ""
        elif held:  # the payment link is out: its stay is what we know
            prop = repo.get_property(held["property_id"])
            ci, co = date.fromisoformat(held["check_in"]), date.fromisoformat(held["check_out"])
            adults, children, wanted = held["adults"], 0, int(held.get("rooms") or 0)
            pref = held["room_type_ids"][0] if len(set(held["room_type_ids"])) == 1 else ""
            early = any("Early check-in" in (b.notes or "") for b in bot._open_hold(phone))
        else:  # no stay yet: what is missing, form_reason price ('To check the price ...', owner 2026-11-26)
            result = self.update_enquiry({"language": style, "reason": "price"})
            result["sent"] = self.out.keys[start:]
            return result
        if prop is None:
            return self._result(False, {"problem": "unknown resort"}, start, enq, "Call update_enquiry first.")
        named = str(args.get("room_type") or "").strip()
        if named:  # the price of THAT room for the same stay; only a question, never a switch
            rt = self._room(repo.list_room_types(prop.id), named) or self.bot._room_named(
                named, repo.list_room_types(prop.id))
            if rt is None:
                return self._result(False, {"problem": f"there is no room type '{named}'"}, start, enq,
                                    "The room types are in the FACTS.")
            pref = rt.id
        bk = {"property_id": prop.id, "check_in": ci.isoformat(), "check_out": co.isoformat(), "adults": adults,
              "children": children, "rooms": wanted, "own": phone}
        if pref:
            bk["pref"] = pref
        parts, _ = self._plan(prop, bk, wanted)
        if not parts and wanted:
            parts, _ = self._plan(prop, {**bk, "rooms": 0}, 0)
        priced_for: dict[str, Any] = {}
        if not parts and not pref:
            # owner, 2026-11-27: a price question is never a dead end. 3 per room in the free rooms, or (a group bigger
            # than every free room) the price of the rooms that ARE free, for as many adults as they hold
            parts, priced_for = self._free_rooms_parts(prop, bk, adults)
        if parts:
            self._apply_beds(parts, enq.extra_beds if (enq.place and enq.check_in and enq.adults)
                             else sum(_beds_on(b) for b in bot._open_hold(phone)))
        if not parts:
            rt = repo.get_room_type(pref) if pref else None
            return self._result(True, {"available": False, **({"room_not_free": rt.name} if rt is not None else {})},
                                start, enq, "No room is free for this stay, so there is no price: say so in one short "
                                "line and offer other dates (or another room). Never the team handoff for a price "
                                "question.")
        price = self._price_of(prop, parts, ci, co, early and len(parts) == 1, adults)
        beds = sum(p["beds"] for p in parts)
        room = " + ".join(_count_name(p["rooms"], p["rt"].name) for p in parts) if len(parts) > 1 else parts[0]["rt"].name
        rooms = sum(p["rooms"] for p in parts)
        facts = {"room_type": room, "rooms": rooms, "extra_beds": beds, "dates": av.fmt_range(ci, co),
                 "nights": (co - ci).days, "price": price}
        if priced_for:
            facts["priced_for_free_rooms"] = priced_for
        if prop.extra_bed_rate:  # live 2026-12-15: 'extra bed cost?' got "the charge isn't shown yet"
            facts["extra_bed_per_night"] = prop.extra_bed_rate
        # owner, 2026-11-26: the price goes as CODE's structured block, its own message; the AI never rewrites it
        self.out.text("price", self._price_block(prop, parts, ci, co, price, per_night=bool(args.get("per_night"))))
        facts["price_block_sent"] = True
        note = ("Only a price answer: nothing is booked or changed. The price block went by itself as its own message: "
                "never repeat or rewrite the amounts; reply() only for anything else the guest asked (or nothing). "
                "Asked about the extra bed cost: say extra_bed_per_night is per extra bed per night.")
        if priced_for.get("adults_left"):
            note += (f" The block is for the {priced_for['rooms']} free rooms ({priced_for['adults']} people), not the "
                     f"whole group: say that in one short line.")
        return self._result(True, facts, start, enq, note)

    def _free_rooms_parts(self, prop: Property, bk: dict[str, Any], adults: int
                          ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """The fewest free rooms that hold the group at up to 3 per room; a group bigger than every free room gets
        all the free rooms for as many adults as they hold. ([], {}) when nothing is free."""
        free_n, most = self._free_capacity(prop, date.fromisoformat(bk["check_in"]), date.fromisoformat(bk["check_out"]))
        if not free_n:
            return [], {}
        target = min(adults, most)
        cap = av.largest_room_cap(self.bot.repo.list_room_types(prop.id))
        if not cap:  # no room type has its capacity saved: nothing can be planned (never a guessed size)
            return [], {}
        for n in range(max(1, -(-target // cap)), free_n + 1):
            parts, _ = self._plan(prop, {**bk, "adults": target, "rooms": n}, n)
            if parts:
                rooms = sum(p["rooms"] for p in parts)
                return parts, ({"rooms": rooms, "adults": target, "adults_left": adults - target}
                               if target < adults else {})
        return [], {}

    def _price_block(self, prop: Property, parts: list[dict[str, Any]], ci: date, co: date,
                     price: dict[str, Any], per_night: bool = False) -> str:
        """The price as short lines (owner's layout): room name, dates, room cost, extra bed, total, advance, balance.
        Several room types: one line each. Every amount comes from _price_of (the dashboard rates)."""
        nights = (co - ci).days
        night_s = f"{nights} night{'s' if nights != 1 else ''}"
        bed_rate = prop.extra_bed_rate or 0
        fee = price.get("early_checkin_fee", 0)
        lines = []
        if len(parts) == 1:
            p = parts[0]
            lines.append(f"*{p['rt'].name}*")
        else:
            lines.append("*" + " + ".join(_count_name(p["rooms"], p["rt"].name) for p in parts) + "*")
        lines += [f"{ci.day} {ci.strftime('%b')} – {co.day} {co.strftime('%b')} ({night_s})", ""]
        beds_total = 0
        for p in parts:
            beds_cost = bed_rate * p["beds"] * nights
            beds_total += beds_cost
            part_fee = fee if len(parts) == 1 else 0
            room_cost = p["total"] - beds_cost - part_fee
            per = price.get("per_room_per_night") if len(parts) == 1 else None
            label = "Room" if len(parts) == 1 else p["rt"].name
            rooms_x = f" × {p['rooms']} rooms" if p["rooms"] > 1 else ""
            if per and per * p["rooms"] * nights == room_cost:
                lines.append(f"{label}: {_money(per)}{rooms_x} × {night_s} = {_money(room_cost)}")
            else:
                lines.append(f"{label}{(' (' + str(p['rooms']) + ' rooms)') if p['rooms'] > 1 else ''}: "
                             f"{_money(room_cost)} ({night_s})")
        per = price.get("per_room_per_night")
        if per_night and not (len(parts) == 1 and per and parts[0]["rooms"] == 1):
            # 'per day / per night' asked (owner, 2026-11-27): one line with the room cost of ONE night
            nightly = sum(p["total"] - bed_rate * p["beds"] * nights - (fee if len(parts) == 1 else 0)
                          for p in parts)
            if nights and nightly % nights == 0:
                lines.append(f"Per night: {_money(nightly // nights)}"
                             + (" (all rooms)" if sum(p["rooms"] for p in parts) > 1 else ""))
        beds = sum(p["beds"] for p in parts)
        if beds:
            each = f" × {beds} beds" if beds > 1 else ""
            lines.append(f"Extra bed: {_money(bed_rate)}{each} × {night_s} = {_money(beds_total)}")
        if fee:
            lines.append(f"Early check-in: {_money(fee)}")
        lines += [f"*Total: {_money(price['total'])}*", "", f"Advance: {_money(price['advance_now'])}",
                  f"Balance at check-in: {_money(price['balance_at_property'])}"]
        return "\n".join(lines)

    # ------------------------------------------------------------------ shared by the tools below

    def _ctx(self, args: dict[str, Any]) -> tuple[int, Enquiry, str, str]:
        """(outbox position, the saved Enquiry with this call's language, language style, i18n language code)."""
        enq = Enquiry.load(self.bot.repo, self.phone)
        style = _style(args, enq.language, self.guest_text or "")
        enq.language = style
        return len(self.out.keys), enq, style, I18N_LANG[style]

    def _the_resort(self, enq: Enquiry, held: list[Any]) -> Property | None:
        """The resort this guest is dealing with: the Enquiry's, the one on their open link, or the only open resort."""
        repo = self.bot.repo
        prop = repo.get_property(enq.place) if enq.place else None
        if prop is None and held:
            prop = repo.get_property(held[0].property_id)
        if prop is None and len(places := self.bot._places()) == 1:
            prop = places[0]
        return prop if prop is not None and prop.active else None

    # ------------------------------------------------------------------ create_booking

    def create_booking(self, args: dict[str, Any]) -> dict[str, Any]:
        """The booking and its payment link, from the stay the room check found available. The name comes only from the
        argument (empty is allowed); mobile 'same' is the WhatsApp number."""
        bot, phone, repo = self.bot, self.phone, self.bot.repo
        start, enq, style, lang = self._ctx(args)
        prop = repo.get_property(enq.place) if enq.place else None
        if enq.paid:  # the enquiry's booking is paid: never re-made or changed here (owner, 2026-11-26)
            return self._result(False, {"problem": "this booking is already paid and cannot be changed here",
                                        "numbers": self._numbers(prop)}, start, enq,
                                "A paid booking is changed only by the team: talk_to_owner(change_or_cancel_paid) "
                                "and the handoff line.")
        if prop is None or not (enq.check_in and enq.check_out and enq.adults) or not (enq.checked or {}).get("available"):
            return self._result(False, {"problem": "no available stay has been checked yet"}, start, enq,
                                "Call update_enquiry with the stay first; the owner's messages for it are sent for you.")
        if (enq.checked or {}).get("extra_bed_pending"):  # the summary and the link wait for the answer
            return self._result(False, {"problem": "the extra-bed question is not answered yet"}, start, enq,
                                "'Do you need an extra bed?' was already sent. When the guest answers, call update_enquiry "
                                "with extra_beds (a number for yes, 0 for no), then create_booking.")
        raw_mobile = str(args.get("mobile") or "").strip()
        if raw_mobile:  # owner, 2026-11-26: the number is checked in code; a fake one makes no booking or link
            mobile = check_mobile(raw_mobile)
            if not mobile:
                st = repo.get_state(phone)
                conv = str((st.get(conversation.STATE_KEY) or {}).get("started_at") or "")
                bad = st.get("bad_mobiles") or {}
                tries = (int(bad.get("n") or 0) if bad.get("conv") == conv else 0) + 1
                st["bad_mobiles"] = {"conv": conv, "n": tries}
                repo.set_state(phone, st)
                if tries >= 3:
                    return self._result(False, {"invalid_mobile": True, "wrong_numbers": tries,
                                                "numbers": self._numbers(prop)}, start, enq,
                                        "Three wrong numbers: reply only \"Please contact the team directly: "
                                        "{numbers}\" in the guest's language. No booking was made.")
                return self._result(False, {"invalid_mobile": True, "wrong_numbers": tries}, start, enq,
                                    "No booking was made. Reply short in the guest's language: \"That number doesn't "
                                    "look right. Please share a valid mobile number.\" The name, if given, is kept.")
            args = {**args, "mobile": mobile}
        ids, _, problem = self._picks(prop, list(enq.room_picks or []), [])
        if problem:
            return self._result(False, {"problem": problem}, start, enq, "Ask the guest which room they mean.")
        pref = ids[0] if len(set(ids)) == 1 else ""
        wanted = len(ids) if len(set(ids)) > 1 else (enq.rooms or 0)
        bk: dict[str, Any] = {"property_id": prop.id, "check_in": enq.check_in.isoformat(),
                              "check_out": enq.check_out.isoformat(), "adults": enq.adults,
                              "children": 0, "rooms": wanted, "own": phone}
        if len(set(ids)) > 1:
            bk["pick"] = ids
        if pref:
            bk["pref"] = pref
        least = av.fewest_rooms(repo.list_room_types(prop.id), enq.adults, 0)
        if wanted and least and wanted < least:
            wanted = bk["rooms"] = least
        parts, mix = self._plan(prop, bk, wanted)
        if parts:
            self._apply_beds(parts, enq.extra_beds if prop.extra_bed_rate else 0)
        if not parts:  # the rooms went to someone else since the check
            enq.checked = None
            enq.save(repo, phone)
            return self._result(False, {"available": False}, start, enq, SENT_NOTE)
        self._price_of(prop, parts, enq.check_in, enq.check_out, enq.early_checkin, enq.adults)  # fills each part's total
        name = str(args.get("guest_name") or "").strip()
        ctx, made, failure = self._make_booking(enq, prop, bk, parts, mix, lang, name, str(args.get("mobile") or "").strip(),
                                                start, early=enq.early_checkin)
        if failure is not None:
            return failure
        self.out.text("summary", ctx.summary_message)
        self.out.text("pay", ctx.pay_message)
        self._big_group_booked_alert(made["booking_id"])
        enq.booking_id, enq.link_open, enq.photo_wish, enq.contact = made["booking_id"], True, None, None
        enq.save(repo, phone)
        return self._result(True, {"summary_and_link_sent": True}, start, enq,
                            "Write nothing more unless the guest asked something else. Never say it is booked or "
                            "confirmed: it is confirmed only when the payment is received.")

    # ------------------------------------------------------------------ check_payment

    def check_payment(self, args: dict[str, Any]) -> dict[str, Any]:
        """Ask the payment provider about the guest's OWN link, at most once every 15 seconds. Only the provider decides."""
        bot, phone, repo = self.bot, self.phone, self.bot.repo
        start, enq, style, lang = self._ctx(args)
        links = [b for b in repo.list_bookings(status="hold", phone=phone, limit=20)
                 if b.payment_link_id and not (b.group_id and b.group_id != b.id)]
        pkg_holds = self._package_holds()
        if not links and not pkg_holds:
            latest = next(iter(repo.list_bookings(phone=phone, limit=1)), None)
            if self._paid_packages() or (latest is not None and latest.status in ("paid", "checked_in", "checked_out")):
                return self._result(True, {"already_paid": True}, start, enq,
                                    "The payment provider confirmed this booking: reply only \"Your booking is already "
                                    "confirmed ✅\".")
            if latest is None:
                return self._result(True, {"no_booking": True}, start, enq,
                                    "There is no booking yet: say so in one short line and offer to help book.")
            return self._result(True, {"checked": False, "reason": "no open payment link"}, start, enq,
                                "There is nothing to check: follow next_step (the guest has no payment link yet).")
        last = bot.__dict__.setdefault("_pay_checked", {})
        if time.monotonic() - last.get(phone, -1e9) < bot.PAY_CHECK_GAP_S:  # just checked: the answer would be the same
            return self._result(True, {"paid": False, "payment_received": False}, start, enq, SENT_NOTE)
        last[phone] = time.monotonic()
        checks_failed: list[Any] = []  # the provider could not be asked about these properties
        for pb in pkg_holds:  # Kanthalloor: the gateway decides; a verified payment goes through the one confirmation path
            try:
                status = bot.payments.link_status(pb["payment_link_id"])
            except Exception as exc:
                log.warning("Payment check failed: %s", exc)
                checks_failed.append(pb["property_id"])
                continue
            if not status.get("paid"):
                continue
            if self.out.dry_run:
                self.out.marker("confirmed")
                return self._result(True, {"paid": True, "applied": False}, start, enq,
                                    "Dry run: the payment was found but nothing was applied.")
            package_booking.handle_event(bot, PaymentEvent("paid", pb["payment_link_id"], pb["id"],
                                                           status.get("payment_id", ""),
                                                           int(status.get("amount_paid") or 0)), bot.clock.now())
            return self._result(True, {"paid": True}, start, Enquiry(paid=True),
                                "The payment is verified by the provider. The confirmation goes out by itself: write "
                                "nothing more.")
        for b in links:
            try:
                status = bot.payments.link_status(b.payment_link_id)
            except Exception as exc:  # the provider being slow must never stop the guest being answered
                log.warning("Payment check failed: %s", exc)
                checks_failed.append(b.property_id)
                continue
            if not status.get("paid"):
                continue
            if self.out.dry_run:  # a dry run never marks anything paid or sends a confirmation
                self.out.marker("confirmed")
                return self._result(True, {"paid": True, "applied": False}, start, enq,
                                    "Dry run: the payment was found but nothing was applied.")
            from app.resort.agent import late_pay
            outcome = late_pay.mark_paid(bot, booking_id=b.id, payment_id=status.get("payment_id", ""), out=self.out)
            if outcome == "late_rooms_gone":  # paid after our hold ended and the rooms are gone: guest + team told
                return self._result(True, {"paid": True, "rooms_released": True}, start, enq,
                                    "The guest was told the team will contact them: write nothing more.")
            if outcome == "paid":  # late_pay closed the enquiry already; this reply is still the paid one (next_step done)
                return self._result(True, {"paid": True}, start, Enquiry(paid=True),
                                    "The confirmation went out by itself: write nothing more.")
            if outcome == "refund_needed":  # paid after the hold ran out and the rooms are gone
                return self._result(True, {"paid": True, "rooms_gone": True,
                                           "numbers": self._numbers(repo.get_property(b.property_id))}, start, enq,
                                    "Give the team's numbers with reply(). Never promise a refund.")
            return self._result(True, {"paid": True, "already_confirmed": True}, start, enq,
                                "The booking was already confirmed: say nothing more.")
        if checks_failed:  # the provider could not be asked: this is NOT 'no payment', so the guest is not told it is missing
            for prop_id in dict.fromkeys(checks_failed):
                if (prop := repo.get_property(prop_id)) is not None:
                    package_booking.alert(bot, prop, "A guest says they paid, but the payment provider could not be checked "
                                                     "just now. Check the booking in Cashfree.")
            return self._result(True, {"paid": False, "payment_check_failed": True}, start, enq,
                                "The payment provider could not be checked just now. Say in one short line that you are "
                                "checking and the booking is confirmed automatically once the payment shows. Never say the "
                                "payment was not received. Never say it is confirmed.")
        return self._result(True, {"paid": False, "payment_received": False}, start, enq,
                            SENT_NOTE + " Never say it is confirmed.")

    # ------------------------------------------------------------------ send_payment_link

    def send_payment_link(self, args: dict[str, Any]) -> dict[str, Any]:
        """The payment link again, only while the hold is live. hold -> the owner's 'pay now' line; others -> the link."""
        bot, phone, repo = self.bot, self.phone, self.bot.repo
        start, enq, style, lang = self._ctx(args)
        reason = str(args.get("reason") or "")
        if reason not in ("lost", "hold", "not_paid_yet"):
            return self._result(False, {"problem": "reason must be lost, hold or not_paid_yet"}, start, enq,
                                "Call again with a valid reason.")
        if enq.per_person and enq.package_booking_id:  # Kanthalloor: the same package booking, renewed if it ran out
            return self.confirm_package({})
        now = bot.clock.now()
        live = [b for b in repo.list_bookings(phone=phone, status="hold", limit=5)
                if b.payment_link_url and b.hold_expires_at and b.hold_expires_at > now]
        if not live:
            latest = next(iter(repo.list_bookings(phone=phone, limit=1)), None)
            if latest is not None and latest.payment_link_id and latest.status in ("hold", "expired") \
                    and not latest.paid_amount:
                return self._relink_same(latest, enq, lang, start)
            return self._result(False, {"open_link": False}, start, enq,
                                "No payment link is open for this guest: follow next_step.")
        b = live[0]
        hold_text = t("hold_pay", lang, url=b.payment_link_url)
        rows = repo.list_chat(phone, limit=200)
        said_hold = any(m.direction == "out" and b.payment_link_url in m.text and m.text.strip() == hold_text.strip()
                        for m in rows[conversation.start_index(rows):])
        if reason == "hold" and not said_hold:  # the hold text goes ONCE per link (2026-11-27); later: the plain link
            self.out.text("hold_pay", hold_text)
        else:
            self.out.text("pay", pay_text(b, lang, now))
        enq.booking_id, enq.link_open = b.id, True
        return self._result(True, {"link_sent": True}, start, enq,
                            "Write nothing more unless the guest asked something else. Never explain the hold or when "
                            "the link expires.")

    def _relink_same(self, old: Any, enq: Enquiry, lang: str, start: int) -> dict[str, Any]:
        """Expired payment link (owner, 2026-11-28): the guest comes back for the link of an unpaid booking whose hold ran
        out, possibly hours later. The provider is asked first: a payment that went through is verified and confirmed
        the normal way (no new link). Otherwise the SAME booking gets a new link for its outstanding advance, once its
        rooms are free again. No new booking, no new summary, the old link is never sent again. A genuine provider error
        goes to the team; rooms that are gone get no link."""
        bot, repo = self.bot, self.bot.repo
        now = bot.clock.now()
        hold = timedelta(minutes=bot.config.hold_minutes)
        prop = repo.get_property(old.property_id)
        numbers = self._numbers(prop)
        if old.group_id:  # a split stay is handled by the team, as the dashboard does
            return self._result(False, {"problem": "split stay", "numbers": numbers}, start, enq,
                                "Reply exactly \"Please contact the team directly: {numbers}\". Promise nothing.")
        try:
            status = bot.payments.link_status(old.payment_link_id)
        except PaymentError as exc:
            log.error("Expired link: the payment status of %s could not be checked: %s", old.id, exc)
            from app.resort.agent import alerts  # technical: the developer gets the exact error
            alerts.dev_alert(bot, exc)
            self.out.staff("staff:alert", f"Expired payment link {old.payment_link_id} of booking {old.id}: its status "
                           f"could not be checked in Cashfree ({exc}). Guest asked to be re-linked; please check it.",
                           bot.staff_numbers(old.property_id))
            return self._result(False, {"problem": "payment status could not be checked", "numbers": numbers}, start,
                                enq, "Reply exactly \"Please contact the team directly: {numbers}\". Promise nothing.")
        if status.get("paid"):  # paid on the old link: verified, confirmed the normal way, no new link
            if self.out.dry_run:
                self.out.marker("confirmed")
                return self._result(True, {"paid": True, "applied": False}, start, enq,
                                    "Dry run: the payment was found but nothing was applied.")
            from app.resort.agent import late_pay
            outcome = late_pay.mark_paid(bot, booking_id=old.id, payment_id=status.get("payment_id", ""), out=self.out)
            return self._result(True, {"paid": True, "outcome": outcome}, start, enq,
                                "The payment is verified. The confirmation goes out by itself (or the team is told): "
                                "write nothing more about a link.")
        rt = repo.get_room_type(old.room_type_id)
        desc = f"{prop.name if prop else ''}: {rt.name if rt else ''} x {old.rooms}, {av.fmt_range(old.check_in, old.check_out)}"
        try:  # the same booking's outstanding advance, a new link (rooms are checked before anything is saved)
            link = bot.payments.create_payment_link(
                old.advance, old.id, old.guest_name, old.guest_phone, desc,
                int((now + max(hold, timedelta(minutes=16))).timestamp()))
        except PaymentError as exc:
            log.error("Expired link: a new link for %s could not be made: %s", old.id, exc)
            from app.resort.agent import alerts  # technical: the developer gets the exact error
            alerts.dev_alert(bot, exc)
            self.out.staff("staff:alert", f"Expired payment link of booking {old.id}: a new Cashfree link could not be "
                           f"made ({exc}). The guest was told to contact the team; please send the payment.",
                           bot.staff_numbers(old.property_id))
            return self._result(False, {"problem": "payment link could not be created", "numbers": numbers}, start, enq,
                                "Reply exactly \"Please contact the team directly: {numbers}\". Promise nothing.")
        try:
            repo.reinstate_hold(old, now, now + hold)
        except SoldOut:  # the rooms went to someone else: the new link is closed, nothing is sent
            try:
                bot.payments.cancel_link(link.id)
            except PaymentError as exc:
                log.warning("Could not close the unused link for %s: %s", old.id, exc)
                from app.resort.agent import alerts  # technical: the developer gets the exact error
                alerts.dev_alert(bot, exc)
            enq.checked, enq.link_open = None, False
            enq.save(repo, self.phone)
            return self._result(False, {"available": False, "problem": "those rooms are no longer free"}, start, enq,
                                "Those rooms are no longer free for these dates. Tell the guest in one short line with "
                                "reply() and offer other dates (update_enquiry). Do not send any link.")
        old_link = old.payment_link_id
        old.status, old.hold_expires_at = "hold", now + hold
        old.payment_link_id, old.payment_link_url = link.id, link.url
        repo.save_booking(old)
        if old_link:
            try:
                bot.payments.cancel_link(old_link)  # closed so it can never be paid at the same amount twice
            except PaymentError as exc:
                log.warning("Could not close the expired link of %s: %s", old.id, exc)
                from app.resort.agent import alerts  # technical: the developer gets the exact error
                alerts.dev_alert(bot, exc)
                self.out.staff("staff:alert", f"Expired payment link {old_link} of booking {old.id} could not be closed "
                               f"({exc}). Close it in Cashfree: it can still be paid at the old amount.",
                               bot.staff_numbers(old.property_id))
        self.out.text("pay", pay_text(old, lang, now))
        enq.booking_id, enq.link_open = old.id, True
        enq.save(repo, self.phone)
        return self._result(True, {"link_sent": True}, start, enq,
                            "Write nothing more unless the guest asked something else. Never explain the hold or when "
                            "the link expires.")

    def _stay_details(self, prop: Property, enq: Enquiry, stay_name: str, outs: list[str], start: int) -> dict[str, Any]:
        """Owner, 2026-12-15 (live: 'A-Frame details' got only a rate and no photo): ONE stay's details at a per-person
        resort, chosen or not. Code sends the owner's stay text (once per chat) and its photos not sent yet; the result
        gives its rate per person for the guest's package (every package before dates) and whether that package's
        itinerary, the same for every stay, is already above. Not sent yet and one package fits: code sends it."""
        bot = self.bot
        doc = packages.doc_of(prop)
        stay = packages.stay_for(doc, stay_name)
        if stay is None:
            enq.save(bot.repo, self.phone)
            return self._result(False, {"problem": f"there is no stay '{stay_name}'; the stays are in PACKAGE KNOWLEDGE"},
                                start, enq, "Call again with a stay from PACKAGE KNOWLEDGE.")
        facts: dict[str, Any] = {"stay": stay["name"]}
        text = packages.stay_text(stay).strip()
        if text in outs:
            facts["stay_text_already_sent"] = True
        else:
            self.out.text(f"stay_details:{stay['id']}", text)
        sent = pp.sent_refs(bot, self.phone, self.out)
        refs = [r for r in packages.photo_refs_of(stay) if r not in sent][:SAMPLE_STAY_PHOTOS]
        if refs:
            self.out.photos(f"photos:{len(refs)}", refs)
        facts.update(photos=len(refs), **_nothing_new(refs, packages.photo_refs_of(stay)))
        nights = (enq.check_out - enq.check_in).days if enq.check_in and enq.check_out else None
        offered = packages.enabled_packages(doc)
        fits = [p for p in offered if p["nights"] == nights] or offered
        facts["rate_per_person"] = {p["name"]: p["rates"][stay["id"]] for p in fits if p["rates"].get(stay["id"])}
        facts["itinerary_same_for_every_stay"] = True
        if len(fits) == 1:
            pkg = fits[0]
            facts["package"] = pkg["name"]
            itinerary = packages.itinerary_text(pkg).strip()
            if enq.package_shown == pkg["id"] or (itinerary and itinerary in outs):
                facts["itinerary_already_sent_above"] = True
            elif itinerary:
                self._send_package(pkg, doc, None, prop)
                facts["itinerary_sent"] = True
        enq.save(bot.repo, self.phone)
        return self._result(True, facts, start, enq, STAY_DETAILS_NOTE + ("" if refs else " " + NO_PHOTO_NOTE))

    def send_details(self, args: dict[str, Any]) -> dict[str, Any]:
        """Owner, 2026-11-26: a 'details' request -> the glimpse (once per conversation) as its own message, then the
        resort's GENERAL photos not sent yet. No availability check, no price, no form. Everything sent already -> the
        'All the photos are sent above.' line. The open booking step comes back so the AI may add ONE short reminder,
        unless that ask is among the bot's last 3 messages."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        held = bot._open_hold(self.phone)
        prop = self._the_resort(enq, held)
        if prop is None:
            return self._result(False, {"problem": "no resort is known yet", "towns": towns_or(bot)}, start, enq,
                                "Ask which location with reply().")
        enq.place = enq.place or prop.id
        rows = bot.repo.list_chat(self.phone, limit=200)
        outs = [m.text for m in rows[conversation.start_index(rows):] if m.direction == "out"]
        if (stay_name := str(args.get("stay") or "").strip()) and prop.pricing == PER_PERSON:
            return self._stay_details(prop, enq, stay_name, [o.strip() for o in outs], start)
        facts: dict[str, Any] = {}
        photos_before = bool(bot._sent_photos(self.phone))  # photos already went in this conversation
        head = _words(next((ln for ln in prop.intro.split("\n") if ln.strip()), ""))
        if prop.intro and not any(head and _words(o)[:len(head)] == head for o in outs):
            rts = sorted((r for r in bot.repo.list_room_types(prop.id) if r.active),
                         key=lambda r: (r.priority is None, r.priority or 0, r.base_rate or 0))
            text = prop.intro
            if rts:  # {price} / {room} in the owner's text: the first-priority room's base rate
                text = text.replace("{price}", _money(rts[0].base_rate)).replace("{room}", rts[0].name)
            self.out.text("glimpse", text)
            facts["glimpse_sent"] = True
        per_person = prop.pricing == PER_PERSON
        if per_person:
            # live, 2026-12-15: a per-person resort keeps its photos in its packages (common photos, each stay's), so
            # the general photos were none and "All the photos are sent above." went with no photo at all. Any
            # per-person resort: its photos and one photo of each stay, and each stay's rate per person for the reply
            shown = self._stay_samples(prop, "")
            if shown["photos"]:
                facts.update(general_photos_sent=shown["photos"], stays_shown=shown["stays"])
        else:
            general = pp.general_photos(prop, pp.sent_refs(bot, self.phone, self.out), bot)
            if general:
                self.out.photos(f"photos:{len(general)}", general)
                facts["general_photos_sent"] = len(general)
        if not facts:  # the owner's line only when photos really went earlier in this chat; else nothing is claimed
            if photos_before:
                self.out.text("all_photos_sent", "All the photos are sent above.")
                facts["all_already_sent"] = True
            else:
                facts["no_photo_uploaded_yet"] = True
        if per_person:
            doc = packages.doc_of(prop)
            nights = (enq.check_out - enq.check_in).days if enq.check_in and enq.check_out else None
            offered = packages.enabled_packages(doc)
            fits = [p for p in offered if p["nights"] == nights] or offered
            facts["rate_per_person"] = {s["name"]: {p["name"]: p["rates"][s["id"]] for p in fits if p["rates"].get(s["id"])}
                                        for s in packages.enabled_stays(doc)}
        # the open booking step: only an ask the bot already made in this conversation, not among its last 3 messages
        step, last3 = "", outs[-3:]
        if enq.next_step == "ask_details" and any("please share these details" in o.lower() for o in outs):
            step = "" if any("please share these details" in o.lower() for o in last3) else "dates"
        elif enq.next_step == "ask_contact" and any("name and mobile" in o.lower() for o in outs):
            step = "" if any("name and mobile" in o.lower() for o in last3) else "name_mobile"
        self.out.move_last(("ai",))  # a reminder the AI already wrote goes after the glimpse and photos
        enq.save(bot.repo, self.phone)
        reminder = (f"You MAY add ONE short reminder in your own words for the open step ({step}), max 10 words"
                    if step else "")
        if per_person:  # the guest asked for details: the rates go in the reply (photos never described as sent if none)
            note = ("Sent by code. In ONE short reply(): each stay's rate per person from rate_per_person, with the package "
                    "name. Never the form, availability or a rate not in rate_per_person. " + (reminder + "." if step else ""))
        elif facts.get("no_photo_uploaded_yet"):
            note = ("Nothing was sent. Answer what they asked in one or two short lines from FACTS with reply(). "
                    + (reminder + "." if step else ""))
        else:
            note = ("Sent by code. Never write the glimpse, prices, availability or the form. "
                    + (reminder + ", via reply(); otherwise send nothing." if step
                       else "Send nothing more (no reply() needed)."))
        if not facts.get("general_photos_sent") and (per_person or facts.get("no_photo_uploaded_yet")):
            note = f"{NO_PHOTO_NOTE} {note}"
        return self._result(True, {**facts, "open_step_reminder": step}, start, enq, note)

    def owner_answer(self, args: dict[str, Any]) -> dict[str, Any]:
        """Owner answers (FAQ, 2026-11-27): the topic's exact dashboard text as its own message, once per conversation.
        The AI picks the topic; code only matches that topic NAME to the dashboard list (the open resort's first)."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        prop = self._the_resort(enq, bot._open_hold(self.phone))
        props = ([prop] if prop else []) + [p for p in bot._places() if not prop or p.id != prop.id]
        rows = [(p, a) for p in props for a in (p.owner_answers or []) if a.get("topic") and a.get("text")]
        want = str(args.get("topic") or "").strip().casefold()
        hit = next((r for r in rows if r[1]["topic"].strip().casefold() == want), None)
        if hit is None and rows:
            close = difflib.get_close_matches(want, [a["topic"].strip().casefold() for _, a in rows], n=1, cutoff=0.6)
            hit = next((r for r in rows if close and r[1]["topic"].strip().casefold() == close[0]), None)
        if hit is None:
            return self._result(False, {"problem": "no such owner answer topic",
                                        "topics": sorted({a["topic"] for _, a in rows})}, start, enq,
                                "Answer from FACTS with reply(); handoff only if FACTS has nothing.")
        _, ans = hit
        rows_chat = bot.repo.list_chat(self.phone, limit=200)
        outs = [m.text for m in rows_chat[conversation.start_index(rows_chat):] if m.direction == "out"]
        head = _words(next((ln for ln in ans["text"].split("\n") if ln.strip()), ""))
        if any(head and _words(o)[:len(head)] == head for o in (*outs, *self.out.texts)):
            return self._result(True, {"already_sent": True, "topic": ans["topic"], "answer_text": ans["text"]},
                                start, enq, "This owner answer was already sent in this chat: do NOT send it again. "
                                "Say it in ONE short line in your own words via reply().")
        self.out.text(f"owner_answer:{ans.get('id', '')}", ans["text"])
        return self._result(True, {"owner_answer_sent": ans["topic"]}, start, enq,
                            "Sent word for word. Add NOTHING about this topic; use reply() only to answer any OTHER "
                            "question in the same message, otherwise send nothing more.")

    def send_map(self, args: dict[str, Any]) -> dict[str, Any]:
        """The resort's Google Maps link, then the booking step still open."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        held = bot._open_hold(self.phone)
        if held:
            enq.booking_id, enq.link_open = held[0].id, True
        prop = self._the_resort(enq, held)
        if prop is None:
            return self._result(False, {"problem": "no resort is known yet", "towns": towns_or(bot)}, start, enq,
                                "Ask which location with reply().")
        if not prop.map_url:
            return self._result(True, {"map": False, "numbers": self._numbers(prop)}, start, enq,
                                "No map link is saved for this resort: say so in one line with the team's numbers.")
        self.out.text("map", f"\U0001F4CD {prop.name}\n{prop.map_url}")
        enq.save(bot.repo, self.phone)
        return self._result(True, {"map": True}, start, enq, SENT_NOTE)

    # ------------------------------------------------------------------ my_bookings (read only)

    def my_bookings(self, args: dict[str, Any]) -> dict[str, Any]:
        """The guest's own recent bookings. Never a booking id, never a payment link (the AI uses send_payment_link)."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        today = bot._today()
        rows = []
        for b in bot.repo.list_bookings(phone=self.phone, limit=5):
            prop = bot.repo.get_property(b.property_id)
            row: dict[str, Any] = {"place": bot._place_label(prop) if prop else "", "check_in": b.check_in.isoformat(),
                                   "check_out": b.check_out.isoformat(), "rooms": b.rooms,
                                   "status": status_name(b.status, "en"), "total": b.total, "paid": b.paid_amount,
                                   "balance_at_property": b.balance}
            if b.status == "hold" and b.payment_link_url:
                row["payment_link_open"] = bool(b.hold_expires_at and b.hold_expires_at > bot.clock.now())
            if b.status == "paid" and b.check_in >= today and (terms := cancellation_terms(prop, b, today)):
                row["if_cancelled_today"] = terms  # the owner's policy, worked out in code
            rows.append(row)
        for pb in package_records(bot, self.phone):  # Kanthalloor packages (2026-12-13: they were missing here)
            prop = bot.repo.get_property(pb["property_id"])
            row = {"place": bot._place_label(prop) if prop else "", "check_in": pb["check_in"],
                   "check_out": pb["check_out"], "package": pb.get("package_name", ""), "stay": pb.get("stay_name", ""),
                   "adults": pb.get("adults"), "status": status_name(pb["status"], "en"), "total": pb.get("total"),
                   "paid": pb.get("paid_amount", 0), "balance_at_property": pb.get("balance")}
            if pb.get("companion_of"):
                row["companion_booking"] = True
            if pb["status"] == "hold":
                row["payment_link_open"] = True
            rows.append(row)
        facts = {"bookings": rows} if rows else {"bookings": [], "info": "this guest has no booking yet"}
        return self._result(True, facts, start, enq,
                            "Read only. Say only what was asked. A cancellation: state only the charge in if_cancelled_today "
                            "and tell them to contact the owner directly to confirm (talk_to_owner).")

    # ------------------------------------------------------------------ change_name

    def change_name(self, args: dict[str, Any]) -> dict[str, Any]:
        """A name correction: the name changes on the guest's open and upcoming bookings; nothing restarts."""
        bot, repo = self.bot, self.bot.repo
        start, enq, style, lang = self._ctx(args)
        raw = "".join(ch for ch in str(args.get("name") or "") if ch.isascii() and (ch.isalpha() or ch in " .'")).strip()[:60]
        if not raw:
            return self._result(False, {"problem": "give the new name in English letters"}, start, enq,
                                "Ask the guest to spell the name.")
        name = " ".join(w[:1].upper() + w[1:] for w in raw.split())
        today, changed = bot._today(), 0
        for b in repo.list_bookings(phone=self.phone, limit=10):
            if b.status in ("hold", "paid", "checked_in") and b.check_out >= today:
                b.guest_name = name
                repo.save_booking(b)
                changed += 1
        guest = repo.get_guest(self.phone)
        if guest is not None:
            guest.name = name
            repo.upsert_guest(guest)
        return self._result(True, {"name_changed_to": name, "bookings_changed": changed}, start, enq, SENT_NOTE)

    # ------------------------------------------------------------------ talk_to_owner

    def talk_to_owner(self, args: dict[str, Any]) -> dict[str, Any]:
        """The team gets a short summary (with the AI's staff_note). The guest gets nothing from here: the AI writes the
        reply itself (e.g. the team's numbers from facts). The agent keeps answering afterwards."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        reason = str(args.get("reason") or "").strip()
        note = str(args.get("staff_note") or "").strip()[:200]
        if reason not in OWNER_REASONS:  # free text instead of a reason: it goes to the staff
            reason, note = "other", (note or reason)[:200]
        prop = self._the_resort(enq, bot._open_hold(self.phone))
        if reason in ("emergency", "emergency_over"):
            return self._emergency(reason, note, start, enq, lang, prop)
        staff_line = note if reason == "other" and note else (f"{OWNER_REASONS[reason]}: {note}" if note
                                                               else OWNER_REASONS[reason])
        self._staff(staff_line, prop.id if prop else None, lang)
        from app.resort.agent import guard
        if guard.numbers_count_recent(bot, self.phone, guard.team_tails(bot)) >= guard.NUMBERS_ALLOWED:
            return self._result(True, {"team_told": True, "reason": reason, "numbers_already_given": True}, start, enq,
                                "The team's numbers are already in your last messages: never give them again. Reply "
                                "one short line without them (another discount ask → 'The price is fixed, sorry.').")
        return self._result(True, {"team_told": True, "reason": reason, "numbers": self._numbers(prop)}, start, enq,
                            "Nothing was sent to the guest: answer with reply(). Never agree to anything yourself, "
                            "never promise a call back or say the team will contact them.")

    # ------------------------------------------------------------------ an emergency (2026-11-28)

    def _emergency(self, reason: str, note: str, start: int, enq: Enquiry, lang: str, prop: Property | None
                   ) -> dict[str, Any]:
        """An emergency: the team gets an URGENT EMERGENCY message right away. It is sent here, not at the end of the
        turn, so the result says whether it really went out (a failed send is never reported as sent). The conversation
        stays in emergency handling until the guest says it is over (emergency_over). Nothing goes to the guest from here."""
        bot, repo = self.bot, self.bot.repo
        numbers = self._numbers(prop)
        if reason == "emergency_over":
            conversation.set_emergency(bot, self.phone, None)
            return self._result(True, {"emergency_over": True}, start, enq,
                                "The emergency is over: answer the guest's last message normally now.")
        conversation.set_emergency(bot, self.phone, note or "an emergency was reported")
        rows = repo.list_chat(self.phone, limit=200)
        said = next((m.text for m in reversed(rows) if m.direction == "in"), "")
        guest = repo.get_guest(self.phone)
        text = "\n".join([
            "URGENT EMERGENCY",
            f"Guest: {guest.name if guest and guest.name else 'name not known'} {display_phone(self.phone)}",
            f"Property: {prop.name if prop else 'not known yet'}",
            f"Guest's message: \"{said[:500]}\"",
            f"Reported: {note or 'see the message'}",
        ])
        team = bot.staff_numbers(prop.id if prop else None)
        if self.out.dry_run:
            self.out.marker("staff:emergency")
            return self._result(True, {"alert_delivered": 0, "dry_run": True, "numbers": numbers}, start, enq,
                                "Dry run: nothing was sent. Reply with the safety advice.")
        delivered = 0
        for number in team:
            try:
                bot.wa.send_text(number, text)
                delivered += 1
            except Exception as exc:  # outside the 24 h window or a network error: counted, never claimed as sent
                log.error("URGENT emergency alert to ...%s failed: %s", number[-4:], exc)
        failed = len(team) - delivered
        if delivered and not failed:
            advice = "The URGENT alert reached the team: you may say the team has been alerted. Now the safety advice, reply()."
        elif delivered:
            advice = "Only part of the team alert reached them: say only that the team has been told."
        else:
            advice = ("The team alert was NOT delivered: never say the team was alerted. Tell the guest with reply(): "
                      f"call 112 or 101 now, and contact the team directly: {numbers}.")
        return self._result(True, {"alert_delivered": delivered, "alert_failed": failed, "numbers": numbers},
                            start, enq, advice)

    # ------------------------------------------------------------------ recall_old_chat (read only)

    def recall_old_chat(self, args: dict[str, Any]) -> dict[str, Any]:
        """What was said in this guest's EARLIER conversations (a 12 h gap, a restart or a confirmed booking ends one). Links are hidden."""
        bot = self.bot
        start, enq, style, lang = self._ctx(args)
        rows = bot.repo.list_chat(self.phone, limit=80)
        older = conversation.since_restart(bot, self.phone, rows[:conversation.start_index(rows)])
        if not older:
            return self._result(True, {"messages": [], "info": "there is no earlier chat with this guest"}, start, enq,
                                "Read only.")
        words = [w for w in str(args.get("query") or "").casefold().split() if len(w) >= 3]
        hits = [m for m in older if any(w in m.text.casefold() for w in words)] if words else []
        chosen = (hits or older)[-30:]
        lines = [f"{m.at.strftime('%d %b')} {'Guest' if m.direction == 'in' else 'Bot'}: "
                 + " ".join("[link]" if w.startswith("http") else w for w in m.text.split())[:300] for m in chosen]
        return self._result(True, {"messages": lines}, start, enq,
                            "Earlier chat, oldest first, links hidden. Never paste a link: use send_payment_link (only "
                            "while the hold is live). Answer only what the guest asked.")

    # ------------------------------------------------------------------ set_language

    def set_language(self, args: dict[str, Any]) -> dict[str, Any]:
        """'English please': that language is locked for the rest of the conversation (a restart clears it)."""
        start, enq, style, lang = self._ctx(args)
        if self.lang is not None:
            style = self.lang.set_lock(style)
        enq.language = style
        enq.save(self.bot.repo, self.phone)
        return self._result(True, {"language": style}, start, enq,
                            f"From now on reply in {style} only, for the rest of this conversation.")

    # ------------------------------------------------------------------ calling a tool by name

    def call(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        """Run one tool the AI asked for. An unknown name or a crash is a normal result, never an exception."""
        handlers = {"update_enquiry": self.update_enquiry, "get_price": self.get_price, "get_add_ons": self.add_ons,
                    "compare_rooms": self.compare_rooms, "send_photos": self.send_photos,
                    "send_map": self.send_map, "send_details": self.send_details,
                    "owner_answer": self.owner_answer,
                    "create_booking": self.create_booking,
                    "check_payment": self.check_payment, "send_payment_link": self.send_payment_link,
                    "my_bookings": self.my_bookings, "change_name": self.change_name,
                    "talk_to_owner": self.talk_to_owner, "recall_old_chat": self.recall_old_chat,
                    "set_language": self.set_language, "confirm_package": self.confirm_package}
        start, enq = len(self.out.keys), Enquiry.load(self.bot.repo, self.phone)
        if self.lang is not None:  # the AI's language for this call, else this turn's (never an older conversation's)
            args = {**(args or {}), "language": self.lang.take((args or {}).get("language"))}
        handler = handlers.get(name)
        if handler is None:
            return self._result(False, {"problem": f"unknown tool {name}"}, start, enq, "Use one of the listed tools.")
        if name in ONCE_TOOLS and name in self.ran:  # a sending tool runs at most once per turn (fix round 2)
            return self._result(True, {"already_done": True}, start, enq, ONCE_NOTE)
        self.ran.append(name)
        try:
            return self._mark_told(handler(args or {}), enq, start)
        except av.AdvanceNotConfigured as exc:  # an owner setting is missing, not a crash: the owner is told, the guest waits
            log.warning("Advance not configured: %s", exc)
            self.bot.alert_staff(f"Booking blocked: {exc}. Save the advance % for the property in the dashboard "
                                 "(Properties > edit > Advance to pay online); until then guests cannot book it.")
            return self._result(False, {"problem": "this room cannot be booked yet", "team_alerted": True}, start, enq,
                                "Tell the guest in one short line that the team will confirm this booking with them "
                                "shortly. Never give a price or an advance amount.")
        except Exception as exc:  # a bad tool call must never leave the guest unanswered
            log.exception("Tool %s failed", name)
            return self._result(False, {"problem": f"internal error: {type(exc).__name__}"}, start, enq,
                                "Say nothing invented; use talk_to_owner.")

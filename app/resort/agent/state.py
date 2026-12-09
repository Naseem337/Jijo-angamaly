"""The one enquiry object (docs/AI_AGENT_DESIGN.md section 2).

The AI sees it every turn as the CURRENT ENQUIRY block (`render()`); only tools change it. It is kept in the guest's
chat state under its own key (`agent`), so the old bot's state (`bk`, `checked`, ...) is never touched.
It holds no price: amounts only ever come from tool results.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

STATE_KEY = "agent"
# A companion enquiry (a second person added after a paid booking): its own record, so the paid enquiry is never changed.
COMPANION_KEY = "agent_companion"
LANGUAGES = ("en", "manglish", "tanglish", "hinglish")

# What the guest or the AI should do next. `check` is the one value beyond the design's list: everything is known but
# no room check has run yet (a tool normally runs it in the same call).
NEXT_STEPS = ("ask_location", "ask_details", "ask_rooms", "check", "ask_extra_bed", "ask_contact", "pay", "done",
              "ask_stay", "confirm_stay", "package_sent")

_NEXT_TEXT = {
    "ask_stay": "per-person package: the package is shown (by code); ask which stay the guest wants, A-Frame or Tent "
                "(code sends the question); pass the choice to update_enquiry as stay_type",
    "confirm_stay": "the stay and the summary are shown (by code): ask the guest to confirm; when they say yes, call "
                    "confirm_package",
    "package_sent": "the guest confirmed the package: the team has the request and will contact them; do not quote a "
                    "payment link or an amount",
    "ask_location": "the resort is not known: ask the location",
    "ask_details": "dates or persons are missing: ask with the details form (only the missing lines)",
    "ask_rooms": "dates and persons are known but the guest has not said how many rooms: ask 'How many rooms would you "
                 "need?' (code sends it); never pick the rooms from the number of guests",
    "check": "everything is known: check the rooms",
    "ask_extra_bed": "a room will hold 3 adults: ask 'Do you need an extra bed?' (one such room) or 'How many extra beds "
                     "do you need?' (two or more) once, then pass the answer to update_enquiry as extra_beds (0 = no)",
    "ask_contact": "rooms are available: ask for the guest's name and mobile number",
    "pay": "guest should pay the advance",
    "done": "booking paid and confirmed",
}


def _day(d: date) -> str:
    return f"{d.day} {d.strftime('%b')}"


@dataclass
class Enquiry:
    place: str | None = None  # resort slug / property id
    check_in: date | None = None
    check_out: date | None = None
    adults: int | None = None
    children: int | None = None
    rooms: int | None = None  # None = the code picks the fewest
    room_picks: list[dict[str, Any]] = field(default_factory=list)  # [{"room_type": "cottage", "count": 1}, {"room_number": "103"}]
    extra_beds: int = 0
    early_checkin: bool = False  # only when the guest asked: it changes the room check's price
    checked: dict[str, Any] | None = None  # last availability result written by code: {"available", "summary", "rooms"}
    booking_id: str | None = None  # internal only, never shown to the guest
    link_open: bool = False
    paid: bool = False
    language: str = "en"  # en | manglish | tanglish | hinglish
    photo_wish: dict[str, Any] | None = None  # photos asked for before any resort: {"kind", "room_type"}; sent once the place is known
    intro_sent: str | None = None  # the resort whose glimpse (Property.intro) was already sent in this enquiry
    contact: dict[str, Any] | None = None  # {"name", "mobile"} of a payment link closed by a layout change, kept for the new link
    bed_asked_for: str | None = None  # "adults|rooms": the layout the extra-bed question was asked for (asked once)
    bed_answered_for: str | None = None  # the layout the guest answered it for (or asked for a bed on their own)
    told: dict[str, Any] | None = None  # {"sig": the stay, "items": what the guest was already told for it}
    started: bool = False  # a tool began a booking (update_enquiry / send_photos): from now on code keeps the open step
    checked_at: str | None = None  # when the last room check ran (ISO time; owner 2026-11-27: kept up to 7 days)
    saved_on: str | None = None  # set when the enquiry comes from an earlier conversation: the old check no longer counts
    dates_passed: bool = False  # the saved dates were in the past when the guest came back
    per_person: bool = False  # the resort is priced per person (packages): no rooms are asked or checked
    stay_type: str | None = None  # per-person resorts: the stay id the guest chose (A-Frame / Tent)
    package_shown: str | None = None  # per-person resorts: the package id whose details were sent in this enquiry
    package_confirmed: bool = False  # per-person resorts: the guest said yes to the summary (team alerted)
    package_booking_id: str | None = None  # per-person resorts: the package booking made for this enquiry (PB-...)
    bbq_kg: int = 0  # per-person resorts: BBQ kilos the guest asked for (0 = none, never added by code)
    asked: dict[str, int] = field(default_factory=dict)  # field -> how many times code asked for it (e.g. {"stay": 1})
    touched_at: str | None = None  # last time the guest's message reached the enquiry (12 h of silence clears `asked`)
    companion_of: str | None = None  # the PAID package booking this companion enquiry belongs to (its adults are only the companion)
    closed_booking: str | None = None  # the PAID booking that closed the last enquiry; the next request starts blank (late_pay)

    @property
    def active(self) -> bool:
        """A booking is under way."""
        return bool(self.started or self.place or self.check_in or self.adults or self.booking_id or self.photo_wish)

    # ------------------------------------------------------------------ computed

    @property
    def nights(self) -> int | None:
        return (self.check_out - self.check_in).days if self.check_in and self.check_out else None

    @property
    def missing(self) -> list[str]:
        """What the next step still needs from the guest."""
        need = []
        if not self.place:
            need.append("place")
        if not self.check_in:
            need.append("check_in")
        if not self.check_out:
            need.append("check_out")
        if not self.adults:
            need.append("adults")
        return need

    @property
    def has_rooms(self) -> bool:
        """The guest has said how many rooms (a number, or the rooms they picked). The guest count never counts."""
        return bool(self.rooms) or bool(self.room_picks)

    @property
    def next_step(self) -> str:
        if self.paid:
            return "done"
        if self.booking_id and self.link_open:
            return "pay"
        if not self.place:
            return "ask_location"
        if self.missing:
            return "ask_details"
        if self.checked is not None and self.checked.get("available") is False:
            return "ask_details"  # not available: other dates are needed
        if self.per_person:  # packages: no rooms are asked or checked (Kanthalloor)
            if not self.stay_type:
                return "ask_stay"
            return "package_sent" if self.package_confirmed else "confirm_stay"
        if not self.has_rooms:
            return "ask_rooms"
        if self.checked is None:
            return "check"
        if self.checked.get("extra_bed_pending"):
            return "ask_extra_bed"
        return "ask_contact"

    # ------------------------------------------------------------------ the AI's view

    def render(self, place_label: str = "") -> str:
        """The CURRENT ENQUIRY block: plain lines, no amounts, no booking id."""
        place = place_label or self.place
        parts = [f"place: {place}" if place else "place: not known yet"]
        if self.check_in:
            parts.append(f"check-in {_day(self.check_in)}")
        if self.check_out:
            n = self.nights
            parts.append(f"check-out {_day(self.check_out)}" + (f" ({n} night{'s' if n != 1 else ''})" if n else ""))
        if self.adults:
            kids = f" + {self.children} child{'ren' if self.children != 1 else ''}" if self.children else ""
            parts.append(f"{self.adults} adult{'s' if self.adults != 1 else ''}{kids}")
        if self.rooms:
            parts.append(f"rooms: {self.rooms}")
        elif self.checked and self.checked.get("rooms"):
            parts.append(f"rooms: {self.checked['rooms']} (code picked)")
        if self.room_picks:
            parts.append("picked: " + ", ".join(self._pick(p) for p in self.room_picks))
        if self.extra_beds:
            parts.append(f"extra beds: {self.extra_beds}")
        if self.early_checkin:
            parts.append("early check-in asked")
        lines = ["CURRENT ENQUIRY", " · ".join(parts)]
        if self.closed_booking and not self.started and not self.place:
            lines.append("the guest's last booking is PAID and closed: this is a NEW enquiry. Ask the location, the dates "
                         "and the adults again. Use the old booking's details (in the chat) only when the guest says so "
                         "(e.g. 'same as before'); never assume them. Booking questions (balance, dates, status) are "
                         "not a new enquiry.")
        if self.saved_on:
            lines.append(f"SAVED from an earlier chat (last checked {self.saved_on}); availability must be checked "
                         "again. If the guest wants to continue booking: FIRST confirm these saved details in one short "
                         "message (e.g. 'Shall I check 12–14 Dec, 3 adults, 1 room at <resort> again?'); a yes → "
                         "update_enquiry (it re-checks now); a change → update_enquiry with it. A plain greeting → the "
                         "normal greeting; mention this only if they talk about booking.")
        if self.dates_passed:
            lines.append("the saved dates have passed: if they want to book, say 'Those dates have passed. Please share "
                         "new dates.' (update_enquiry gives the form lines)")
        if self.checked is not None:
            if self.checked.get("available") is False:
                lines.append("checked: not available for these dates")
            else:
                lines.append("checked: available" + (f" — {self.checked['summary']}" if self.checked.get("summary") else ""))
        if self.paid:
            lines.append("payment: paid, booking confirmed")
        elif self.booking_id:
            lines.append("payment link: " + ("open, not paid" if self.link_open else "none open (expired or not made)"))
        if self.missing:
            lines.append("still needed: " + ", ".join(m.replace("_", "-") for m in self.missing))
        lines.append(f"next step: {_NEXT_TEXT[self.next_step]}")
        return "\n".join(lines)

    @staticmethod
    def _pick(p: dict[str, Any]) -> str:
        name = p.get("room_type") or (f"room {p['room_number']}" if p.get("room_number") else "?")
        return f"{p['count']} x {name}" if p.get("count") else str(name)

    # ------------------------------------------------------------------ storing

    def to_dict(self) -> dict[str, Any]:
        return {"place": self.place, "check_in": self.check_in.isoformat() if self.check_in else None,
                "check_out": self.check_out.isoformat() if self.check_out else None, "adults": self.adults,
                "children": self.children, "rooms": self.rooms, "room_picks": self.room_picks,
                "extra_beds": self.extra_beds, "early_checkin": self.early_checkin, "checked": self.checked, "booking_id": self.booking_id,
                "link_open": self.link_open, "paid": self.paid, "language": self.language,
                "photo_wish": self.photo_wish, "intro_sent": self.intro_sent,
                "bed_asked_for": self.bed_asked_for, "bed_answered_for": self.bed_answered_for,
                "contact": self.contact, "started": self.started, "told": self.told,
                "checked_at": self.checked_at, "saved_on": self.saved_on, "dates_passed": self.dates_passed,
                "per_person": self.per_person, "stay_type": self.stay_type, "package_shown": self.package_shown,
                "package_confirmed": self.package_confirmed,
                "package_booking_id": self.package_booking_id, "bbq_kg": self.bbq_kg,
                "asked": self.asked, "touched_at": self.touched_at, "closed_booking": self.closed_booking,
                "companion_of": self.companion_of}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Enquiry:
        d = data or {}

        def day(key: str) -> date | None:
            try:
                return date.fromisoformat(d[key]) if d.get(key) else None
            except ValueError:
                return None

        lang = d.get("language") if d.get("language") in LANGUAGES else "en"
        return cls(place=d.get("place"), check_in=day("check_in"), check_out=day("check_out"), adults=d.get("adults"),
                   children=d.get("children"), rooms=d.get("rooms"), room_picks=list(d.get("room_picks") or []),
                   extra_beds=int(d.get("extra_beds") or 0), early_checkin=bool(d.get("early_checkin")),
                   checked=d.get("checked"), booking_id=d.get("booking_id"),
                   link_open=bool(d.get("link_open")), paid=bool(d.get("paid")), language=lang,
                   photo_wish=d.get("photo_wish") or None, intro_sent=d.get("intro_sent") or None,
                   bed_asked_for=d.get("bed_asked_for") or None, bed_answered_for=d.get("bed_answered_for") or None,
                   contact=d.get("contact") or None, started=bool(d.get("started")), told=d.get("told") or None,
                   checked_at=d.get("checked_at") or None, saved_on=d.get("saved_on") or None,
                   dates_passed=bool(d.get("dates_passed")),
                   per_person=bool(d.get("per_person")), stay_type=d.get("stay_type") or None,
                   package_shown=d.get("package_shown") or None,
                   package_confirmed=bool(d.get("package_confirmed")),
                   package_booking_id=d.get("package_booking_id") or None, bbq_kg=int(d.get("bbq_kg") or 0),
                   asked={k: int(v) for k, v in (d.get("asked") or {}).items()}, touched_at=d.get("touched_at") or None,
                   closed_booking=d.get("closed_booking") or None,
                   companion_of=d.get("companion_of") or None)

    @classmethod
    def load(cls, repo: Any, phone: str) -> Enquiry:
        state = repo.get_state(phone)
        return cls.from_dict(state.get(COMPANION_KEY) or state.get(STATE_KEY))

    def save(self, repo: Any, phone: str) -> None:
        """Writes only the `agent` key; every other key of the guest's state (the old bot's) stays as it is."""
        state = repo.get_state(phone)
        state[COMPANION_KEY if self.companion_of else STATE_KEY] = self.to_dict()
        repo.set_state(phone, state)


def clear_companion(repo: Any, phone: str, booking_id: str | None = None) -> None:
    """Remove the companion record of this chat. With a booking id, only when the record belongs to that booking (a newer
    companion record is left alone). Without one, the record is removed whatever its booking."""
    state = repo.get_state(phone)
    record = state.get(COMPANION_KEY)
    if record is None or (booking_id and record.get("package_booking_id") != booking_id):
        return
    state.pop(COMPANION_KEY, None)
    repo.set_state(phone, state)

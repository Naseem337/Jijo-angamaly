"""Resort data model: properties, room types, rate rules, bookings, guests.

Money is whole rupees (int). Dates are `date` (check_out is the morning the guest leaves,
so a stay of check_in..check_out covers the nights check_in, ..., check_out - 1).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import date, datetime

BOOKING_STATUSES = ("hold", "paid", "checked_in", "checked_out", "failed", "expired", "cancelled")
# Statuses that keep rooms blocked. A hold only blocks until hold_expires_at.
BLOCKING = ("hold", "paid", "checked_in", "checked_out")


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(3).upper()}"


@dataclass
class Property:
    name: str
    city: str = ""
    place: str = ""  # how guests say it: "Kanthalloor, Munnar". Shown in the bot's first question
    group: str = ""  # the owner's category for this property (free text, e.g. a brand). Bookings can be filtered by it; "" = none
    description: str = ""
    # Owner settings with NO default: "" / None = not saved yet. Anything that needs one refuses with a clear message.
    checkin_time: str = ""  # HH:MM, required before a booking is held
    checkout_time: str = ""  # HH:MM, required before a booking is held
    advance_pct: int | None = None  # % of every room booking's total paid online, and the one setting all room types use (packages have their own)
    advance_pct_set: bool = False  # True once the owner saved advance_pct in the dashboard (package bookings need it)
    # Adults are persons above this age (owner's rule, set in the dashboard). Children are not asked or counted.
    adult_min_age: int | None = None
    # Kanthalloor package payment links: minutes before an unpaid hold (and its link) ends. Set in the dashboard, saved
    # with each package booking. None = not set: package payment links are refused until the owner saves it.
    package_link_minutes: int | None = None
    # what the nightly rate is multiplied by: "room" (per room) or "person" (per adult). None = not saved: no price is made
    pricing_basis: str | None = None
    gst_pct: int | None = None  # saved in the dashboard (0 = rates already include GST); None = not saved yet
    address: str = ""
    map_url: str = ""
    photo_urls: list[str] = field(default_factory=list)
    staff_numbers: list[str] = field(default_factory=list)  # E.164, get the handoff / booking alerts
    contact_numbers: list[str] = field(default_factory=list)  # E.164, the owner's numbers the bot gives to guests
    extra_bed_rate: int = 0  # per bed per night, rupees; 0 = no extra beds offered
    highlights: list[str] = field(default_factory=list)  # short selling points: "Infinity pool", "Mountain view"
    policies: str = ""  # cancellation / refund / house rules, in the resort's own words
    intro: str = ""  # the "glimpse" sent once rooms are found for the guest's dates; {price} = the per-night price
    meal_plan: str = ""  # shown on the enquiry summary, e.g. "Stay Only"
    stay_info: str = ""  # sent after the booking confirmation and the policy: location, caretaker, check-in, Wi-Fi
    early_checkin_time: str = ""  # e.g. "06:00"; empty = early check-in not offered
    early_checkin_rate: int = 0  # rupees per room
    gstin: str = ""  # shown on invoices
    invoice_prefix: str = ""  # required for invoices (dashboard); "" = not saved yet
    # Refund of the amount paid, by days left before check-in (first row whose days_before <= days left wins).
    cancel_policy: list[dict] = field(default_factory=list)  # the owner's tiers; [] = none saved yet
    # Owner answers (FAQ, 2026-11-27): [{"id", "topic", "examples", "text"}]; the agent's owner_answer tool sends "text"
    # word for word. None = never set (the seed may fill it once); [] = the owner deleted them all.
    owner_answers: list[dict] | None = None
    active: bool = True
    # "room" (rooms and rates, the default) or "per_person" (packages with a duration, priced per guest; Kanthalloor)
    pricing: str = "room"
    # The per-person package content the owner edits in the dashboard (app/resort/packages.py): packages, stays, sections
    packages: dict = field(default_factory=dict)
    # Bumped on every saved change to `packages`. A form carries the version it was loaded with; a save from an older
    # version is refused (dashboard conflict), so two administrators cannot silently overwrite each other's packages.
    packages_version: int = 0
    id: str = field(default_factory=lambda: new_id("P"))


PER_PERSON = "per_person"


@dataclass
class RoomType:
    property_id: str
    name: str
    units: int | None = None  # how many of these rooms the property has (owner, dashboard); None = not saved yet
    # Room capacity, saved in the dashboard. None = not saved yet: the room type is not offered until it is set.
    max_adults: int | None = None  # the most adults one room takes
    adults_per_room_default: int | None = None  # adults put in each room by default (the guest may ask for fewer rooms)
    max_children: int | None = None  # per room
    max_occupancy: int | None = None  # adults + children per room
    base_rate: int | None = None  # per room per night, rupees (owner, dashboard); None = not saved yet
    weekend_rate: int | None = None  # Fri and Sat nights, if different
    description: str = ""
    amenities: str = ""
    photo_urls: list[str] = field(default_factory=list)
    priority: int | None = None  # owner's offer order: 1 = offered first; None = not saved yet (room not offered)
    # Unused since 2026-12-07: the advance % is one setting per property (Property.advance_pct). Kept so stored rows load.
    advance_pct: int | None = None
    room_list: list[str] = field(default_factory=list)  # room numbers in priority order: the first free one is given first
    number_photos: dict[str, list[str]] = field(default_factory=dict)  # room number -> that room's own photos
    active: bool = True
    id: str = field(default_factory=lambda: new_id("RT"))


@dataclass
class RateRule:
    """Season / festival price: nights in [start, end] (both inclusive) cost `rate` per room."""

    room_type_id: str
    start: date
    end: date
    rate: int
    label: str = ""
    id: str = field(default_factory=lambda: new_id("RR"))


@dataclass
class Booking:
    property_id: str
    room_type_id: str
    guest_phone: str
    check_in: date
    check_out: date
    adults: int
    children: int
    rooms: int
    total: int  # for the whole stay, rupees
    advance: int  # to pay now, rupees
    created_at: datetime
    status: str = "hold"
    guest_name: str = ""
    language: str = "en"
    hold_expires_at: datetime | None = None
    paid_at: datetime | None = None
    payment_link_id: str = ""
    payment_link_url: str = ""
    razorpay_payment_id: str = ""
    payment_method: str = ""  # online (Cashfree) | cash | upi | card | bank_transfer
    payment_ref: str = ""  # transaction / receipt / UTR number
    amount_paid: int = 0  # rupees actually received so far
    payment_note: str = ""
    received_by: str = ""  # staff email for cash / manual payments
    checked_in_at: datetime | None = None
    checked_out_at: datetime | None = None
    room_numbers: str = ""  # physical rooms given at check-in, e.g. "101, 102"
    cancel_reason: str = ""
    notes: str = ""
    group_id: str = ""  # one stay split over room types (1 Basic + 1 Standard): every part has the first part's id
    advance_pct: int = 0  # the room category's advance % this booking was priced with (snapshot; 0 = before it was stored)
    # Terms copied from the property when the booking was first stored: {"checkin_time", "checkout_time",
    # "cancel_policy"}. Later dashboard edits never change them. {} = booking stored before terms were recorded.
    terms: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: new_id("RB"))

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    @property
    def paid_amount(self) -> int:
        """Rupees received so far (older paid bookings didn't store it: they paid the advance)."""
        return self.amount_paid or (self.advance if self.status == "paid" else 0)

    @property
    def balance(self) -> int:
        """Still to pay at the property."""
        return max(self.total - self.paid_amount, 0)


@dataclass
class Guest:
    phone: str
    name: str = ""
    language: str = "en"
    offers_consent: bool = False  # said yes to offers / alerts
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    notes: str = ""


@dataclass
class ChatMessage:
    phone: str
    direction: str  # "in" | "out"
    text: str
    at: datetime
    source: str = "text"  # text | voice | button | system | staff
    wamid: str = ""  # WhatsApp's id of the message, so a guest's swipe-reply to it can be found


@dataclass
class DashboardUser:
    email: str
    password_hash: str
    name: str = ""
    role: str = "owner"  # owner | manager
    property_ids: list[str] = field(default_factory=list)  # empty = all properties
    active: bool = True


CHARGE_CATEGORIES = ("food", "activity", "laundry", "extra_bed", "transport", "other")


@dataclass
class Charge:
    """An extra on the guest's bill (food, activity, laundry...). Room rent is the booking total."""

    booking_id: str
    description: str
    amount: int  # rupees, always positive
    at: datetime
    category: str = "other"
    added_by: str = ""
    id: str = field(default_factory=lambda: new_id("CH"))


@dataclass
class Refund:
    booking_id: str
    amount: int  # rupees
    at: datetime
    method: str = "cash"  # cash | upi | bank_transfer | online
    ref: str = ""
    note: str = ""
    by: str = ""
    id: str = field(default_factory=lambda: new_id("RF"))


@dataclass
class IdProof:
    """A guest's ID photo sent on WhatsApp. `data` is the image; only the last 4 digits are kept as text."""

    booking_id: str
    guest_no: int  # 1 = lead guest, 2 = next adult ...
    id_type: str  # aadhaar | passport | driving_licence | voter_id | other | later
    received_at: datetime
    last4: str = ""
    mime: str = ""
    data: bytes = b""
    status: str = "received"  # received | verified | rejected | pending (promised for check-in)
    verified_by: str = ""
    delete_after: date | None = None
    id: str = field(default_factory=lambda: new_id("ID"))

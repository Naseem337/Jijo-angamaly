"""The booking confirmation ("glimpse") sent once a payment is confirmed: the owner's template, filled by code from the
booking. A missing value raises GlimpseError (the field name). `text_or_failure` then alerts the developer with the booking
id and the field, and the guest gets only FAILURE_LINE."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Callable

from app.resort.agent import alerts

FAILURE_LINE = "Your payment is received. Our team will send your booking details shortly."

TEMPLATE = (
    "Following are the glimpse of your booking,\n"
    "\n"
    "Guest - {guest_name}\n"
    "{mobile}\n"
    "Check in - {check_in}\n"
    "Check out - {check_out}\n"
    "{nights} Nights\n"
    "{adults} PAX\n"
    "{unit_line}\n"
    "*{stay_or_room_name}*\n"
    "{meal_line}"
    "\n"
    "Room Cost - {room_cost}\n"
    "Total Cost - {total}\n"
    "\n"
    "Advance Paid - {advance_paid}\n"
    "Balance Payable - {balance}\n"
    "{confirmed}"
)
CONFIRMED = "*Booking Confirmed ✅*"


class GlimpseError(Exception):
    def __init__(self, field: str) -> None:
        super().__init__(f"missing value: {field}")
        self.field = field


def _ordinal(day: int) -> str:
    if 11 <= day % 100 <= 13:
        return f"{day}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def fmt_date(d: date) -> str:
    """10th Jan 27, 13th Jan 27."""
    return f"{_ordinal(d.day)} {d:%b} {d:%y}"


def fmt_mobile(phone: str) -> str:
    """An Indian 10-digit number as '61816 17890'. Any other number is shown as stored (country code, then as stored)."""
    if not phone:
        raise GlimpseError("mobile")
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
        return f"{digits[:5]} {digits[5:]}"
    if len(digits) == 10 and not phone.startswith("+"):
        return f"{digits[:5]} {digits[5:]}"
    return phone


def fmt_money(amount: int | float) -> str:
    return f"{int(amount):,}"


def _need(value: Any, field: str) -> Any:
    if value is None or value == "":
        raise GlimpseError(field)
    return value


def compose(values: dict[str, str], *, paid: int, advance: int) -> str:
    """The template with its values. 'Booking Confirmed' is shown only when the advance is paid in full."""
    confirmed = CONFIRMED if paid >= advance else ""
    return TEMPLATE.format(**values, confirmed=confirmed).rstrip("\n")


def room_text(bot: Any, b: Any) -> str:
    """Room-based properties (Alleppey): the room count and the room type name. The meal plan is the property's."""
    prop = _need(bot.repo.get_property(b.property_id), "property")
    room_type = _need(bot.repo.get_room_type(b.room_type_id), "room_type")
    meal = _need(prop.meal_plan, "meal_plan")
    rooms = _need(b.rooms, "rooms")
    values = {
        "guest_name": _need(b.guest_name, "guest_name"), "mobile": fmt_mobile(b.guest_phone),
        "check_in": fmt_date(b.check_in), "check_out": fmt_date(b.check_out),
        "nights": (b.check_out - b.check_in).days, "adults": _need(b.adults, "adults"),
        "unit_line": "1 Room" if rooms == 1 else f"{rooms} Rooms",
        "stay_or_room_name": _need(room_type.name, "room_type_name"), "meal_line": f"*{meal}*\n",
        "room_cost": fmt_money(b.total), "total": fmt_money(b.total),
        "advance_paid": fmt_money(b.amount_paid), "balance": fmt_money(b.total - b.amount_paid),
    }
    return compose(values, paid=b.amount_paid, advance=b.advance)


def package_text(bot: Any, pb: dict[str, Any]) -> str:
    """Per-head properties (Kanthalloor): the unit count and the stay type ('2 Tents', '1 A-Frame'). The meal line is the
    property's stored meal plan and is left out when none is stored."""
    prop = _need(bot.repo.get_property(pb["property_id"]), "property")
    stay = _need(pb.get("stay_name"), "stay_name")
    units = len(pb.get("units") or [])
    if units < 1:
        raise GlimpseError("units")
    is_tent = stay.lower().startswith("tent")  # the owner's stay names are 'Tent' and 'A-Frame'
    unit_word = ("Tent" if units == 1 else "Tents") if is_tent else stay
    paid = pb.get("paid_amount") or 0
    values = {
        "guest_name": _need(pb.get("guest_name"), "guest_name"), "mobile": fmt_mobile(pb["phone"]),
        "check_in": fmt_date(date.fromisoformat(pb["check_in"])), "check_out": fmt_date(date.fromisoformat(pb["check_out"])),
        "nights": _need(pb.get("nights"), "nights"), "adults": _need(pb.get("adults"), "adults"),
        "unit_line": f"{units} {unit_word}", "stay_or_room_name": stay,
        "meal_line": f"*{prop.meal_plan}*\n" if prop.meal_plan else "",
        "room_cost": fmt_money(pb["total"]), "total": fmt_money(pb["total"]),
        "advance_paid": fmt_money(paid), "balance": fmt_money(pb["total"] - paid),
    }
    return compose(values, paid=paid, advance=pb["advance"])


def text_or_failure(bot: Any, booking_id: str, build: Callable[[], str]) -> str:
    """The confirmation text. On a missing value the developer is alerted with the booking id and the field, and the guest
    gets only FAILURE_LINE."""
    try:
        return build()
    except GlimpseError as exc:
        alerts.dev_alert(bot, f"Booking confirmation for {booking_id} could not be filled: field '{exc.field}' is missing. "
                              "The guest got only the failure line.")
        return FAILURE_LINE

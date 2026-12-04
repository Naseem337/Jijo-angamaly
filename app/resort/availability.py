"""Pure booking rules: who fits in how many rooms, what a stay costs, what is free.

No I/O here besides the ResortRepo calls passed in, so everything is easy to test. The bot and the
dashboard both call these functions; the AI never decides a price, a capacity or availability.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.resort.models import BLOCKING, Booking, Property, RateRule, RoomType



# --------------------------------------------------------------------------- capacity
#
# Every number here is the owner's, saved in the dashboard (Rooms and rates). A room type with any of them unset is not
# offered and never guessed: usable_capacity() is False and the functions below treat it as holding nobody.
#
# The owner's room rule (2026-11-24): persons are ADULTS above the property's age limit only (children are not asked and
# not counted). The guest may choose fewer rooms than the default, up to the room's maximum adults in one room. An extra
# bed is never added by itself: it is asked once, only when a room will hold more adults than its default.


class SettingNotConfigured(ValueError):
    """An owner setting this operation needs is not saved in the dashboard. The operation is refused; the text says what."""


def _whole(value: object, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def usable_capacity(rt: RoomType) -> bool:
    """True when the room type's owner capacity is saved: max adults, default adults per room, max guests per room."""
    return (_whole(rt.max_adults, 1) and _whole(rt.adults_per_room_default, 1) and _whole(rt.max_occupancy, 1)
            and _whole(rt.max_children, 0))


def capacity_gaps(rt: RoomType) -> list[str]:
    """The capacity settings still to be saved for this room type (empty when it is usable)."""
    names = {"max_adults": "Max adults per room", "adults_per_room_default": "Adults per room (default)",
             "max_occupancy": "Max guests per room (total)", "max_children": "Max children per room"}
    return [label for key, label in names.items() if not usable_capacity(rt) and not _field_ok(rt, key)]


def _field_ok(rt: RoomType, key: str) -> bool:
    return _whole(getattr(rt, key), 0 if key == "max_children" else 1)


def min_rooms(rt: RoomType, adults: int, children: int) -> int | None:
    """Fewest rooms of this type that can hold the party, or None if one party can't fit
    in this room type at all (e.g. no children allowed but children came, or capacity not saved)."""
    if adults < 1 or children < 0 or not usable_capacity(rt):
        return None
    if children and rt.max_children < 1:
        return None
    cap = room_cap(rt)
    return max(
        -(-adults // cap),  # ceil division
        -(-(adults + children) // rt.max_occupancy),
        -(-children // rt.max_children) if children else 1,
    )


def room_options(rt: RoomType, adults: int, children: int, available_units: int) -> list[int]:
    """Room counts the guest may pick: from the minimum needed up to what is free and sensible
    (each room needs at least one adult). 10 people in one room is never offered."""
    low = min_rooms(rt, adults, children)
    if low is None:
        return []
    high = min(available_units, adults)
    return list(range(low, high + 1)) if low <= high else []


def room_cap(rt: RoomType) -> int:
    """The most adults one room of this type takes: the owner's 'Max adults per room' (never above the guests-per-room
    total). 0 when the capacity is not saved."""
    if not usable_capacity(rt):
        return 0
    return min(rt.max_adults, rt.max_occupancy)


def base_per_room(rt: RoomType) -> int:
    """Adults a room takes by default: the owner's 'Adults per room (default)'. 0 when not saved."""
    if not usable_capacity(rt):
        return 0
    return min(rt.adults_per_room_default, room_cap(rt))


def largest_room_cap(rts: list[RoomType]) -> int:
    """The biggest room (most adults) among these room types; 0 if none has its capacity saved."""
    return max((room_cap(rt) for rt in rts), default=0)


def extra_bed_slots(rt: RoomType) -> int:
    """Adults above the default that one room can take (where an extra bed would be asked). 0 when not saved."""
    return max(0, room_cap(rt) - base_per_room(rt))


def lowest_default(rts: list[RoomType]) -> int:
    """The smallest saved 'adults per room (default)' among the usable room types of a property. The extra-bed question
    is asked when a room would hold more than this, so it is never missed for any room type. 0 when none is usable."""
    return min((base_per_room(rt) for rt in rts if usable_capacity(rt)), default=0)


def rooms_above_default(adults: int, rooms: int, default: int) -> int:
    """How many rooms hold more than `default` adults when `adults` are spread as evenly as possible over `rooms`
    rooms. Only then is the extra-bed question asked."""
    if rooms < 1 or default < 1:
        return 0
    low, extra = divmod(adults, rooms)  # `extra` rooms hold low + 1 adults, the others low
    return (extra if low + 1 > default else 0) + ((rooms - extra) if low > default else 0)


def plan_rooms(rt: RoomType, adults: int, children: int, free: int, wanted: int = 0,
               beds_ok: bool = True) -> tuple[int, int] | None:
    """(rooms, extra beds) for the adults in this room type, or None if it can't. Extra beds are never planned (0):
    - normally enough rooms at the default adults per room;
    - FEWER rooms only when the guest asks for that number: then up to the room's maximum adults per room."""
    if adults < 1 or not usable_capacity(rt):
        return None
    cap, base = room_cap(rt), base_per_room(rt)
    if wanted:
        if not (-(-adults // cap) <= wanted <= min(free, adults)):
            return None
        return wanted, 0
    rooms = min(-(-adults // base), adults)
    if rooms > free or adults > rooms * cap:
        return None
    return rooms, 0


def fewest_rooms(rts: list[RoomType], adults: int, children: int) -> int:
    """The fewest rooms any room type could take the adults in, at the largest room's maximum (for 'at least N rooms')."""
    return min((-(-adults // room_cap(rt)) for rt in rts if room_cap(rt)), default=0)


def party_fits(rooms: list[RoomType], adults: int, children: int, by_base: bool = True) -> bool:
    """Can these rooms (one entry per room) hold the adults at the default per room (by_base) or at the maximum per room,
    with at least one adult in each room?"""
    per = base_per_room if by_base else room_cap
    return len(rooms) <= adults and adults <= sum(per(r) for r in rooms)


def mixed_rooms(free: list[tuple[RoomType, int]], adults: int, children: int,
                wanted: int = 0, beds_ok: bool = True) -> list[tuple[RoomType, int]] | None:
    """The owner's priority across room types (2026-11-19): the fewest rooms (or `wanted` rooms) taken from the top of
    the priority list, e.g. 1 Basic View (the last one free) + 1 Standard for 4 guests. `free` is (room type, free
    rooms) in priority order. Returns [(room type, rooms), ...] or None if no set of rooms fits."""
    units = [rt for rt, n in free for _ in range(max(n, 0)) if usable_capacity(rt)]
    for n in ([wanted] if wanted else range(1, min(len(units), adults) + 1)):
        pick = units[:n]
        # the guest asked for this number of rooms: up to the room's maximum adults (owner, 2026-11-24)
        if len(pick) == n and (party_fits(pick, adults, children) or (wanted and party_fits(pick, adults, children, False))):
            out: list[tuple[RoomType, int]] = []
            for rt in pick:
                if out and out[-1][0] is rt:
                    out[-1] = (rt, out[-1][1] + 1)
                else:
                    out.append((rt, 1))
            return out
    return None


# --------------------------------------------------------------------------- price


def night_rate(rt: RoomType, rules: list[RateRule], night: date) -> int:
    """Rate for one night of one room: season rule > weekend rate > base rate. When season prices overlap, the
    shortest date range wins (a 2-day festival inside a 3-week season), and the one added last breaks a tie."""
    matching = [(rule.end - rule.start, -i, rule) for i, rule in enumerate(rules) if rule.start <= night <= rule.end]
    if matching:
        return min(matching, key=lambda m: (m[0], m[1]))[2].rate
    if rt.weekend_rate is not None and night.weekday() in (4, 5):  # Fri, Sat
        return rt.weekend_rate
    return rt.base_rate


class AdvanceNotConfigured(ValueError):
    """The room category has no advance percentage saved in the dashboard. No payment link is made for it."""


def advance_for(rt: RoomType, total: int) -> int:
    """The advance for a total priced in this room category, with the category's own saved percentage."""
    if not isinstance(rt.advance_pct, int) or isinstance(rt.advance_pct, bool) or not 1 <= rt.advance_pct <= 100:
        raise AdvanceNotConfigured(f"the advance for the room type '{rt.name}' is not set in the dashboard "
                                   f"(Rooms and rates > {rt.name} > advance)")
    return round(total * rt.advance_pct / 100)


@dataclass(frozen=True)
class Quote:
    nights: int
    rooms: int
    subtotal: int
    gst: int
    total: int
    advance: int
    per_night: list[tuple[date, int]]
    advance_pct: int = 0  # the category's percentage used for `advance` (snapshot)


def quote(prop: Property, rt: RoomType, rules: list[RateRule], check_in: date, check_out: date,
          rooms: int, extra_beds: int = 0) -> Quote:
    """Room rent for every night plus `extra_beds` at the property's per-bed-per-night rate."""
    nights = (check_out - check_in).days
    per_night = [(check_in + timedelta(days=i), night_rate(rt, rules, check_in + timedelta(days=i)))
                 for i in range(nights)]
    subtotal = sum(rate for _, rate in per_night) * rooms + extra_beds * prop.extra_bed_rate * nights
    if prop.gst_pct is None:  # saved in the dashboard (0 = rates include GST); never guessed
        raise SettingNotConfigured(f"the GST % for {prop.name or 'this property'} is not set in the dashboard "
                                   "(Properties > edit > GST)")
    gst = round(subtotal * prop.gst_pct / 100)
    total = subtotal + gst
    advance = advance_for(rt, total)  # this category's own percentage; a missing one raises (no payment link)
    return Quote(nights, rooms, subtotal, gst, total, advance, per_night, rt.advance_pct)


# --------------------------------------------------------------------------- availability


def booking_blocks(b: Booking, now: datetime) -> bool:
    if b.status not in BLOCKING:
        return False
    if b.status == "hold":
        return b.hold_expires_at is not None and b.hold_expires_at > now
    return True


def free_units(rt: RoomType, bookings: list[Booking], check_in: date, check_out: date, now: datetime) -> int:
    """Rooms of this type free on EVERY night of the stay."""
    worst = 0
    day = check_in
    while day < check_out:
        used = sum(b.rooms for b in bookings
                   if b.room_type_id == rt.id and booking_blocks(b, now) and b.check_in <= day < b.check_out)
        worst = max(worst, used)
        day += timedelta(days=1)
    return max(rt.units - worst, 0)


def split_rooms(text: str) -> list[str]:
    """'101, 102' or one per line -> ['101', '102'] (no blanks, no repeats, order kept)."""
    out: list[str] = []
    for part in text.replace("\n", ",").split(","):
        if part.strip() and part.strip() not in out:
            out.append(part.strip())
    return out


def allocate_rooms(rt: RoomType, b: Booking, others: list[Booking], now: datetime) -> list[str]:
    """The highest-priority rooms of rt.room_list that no other live booking holds on any night of b's stay.
    Returns at most b.rooms numbers (fewer if the list is short or the rooms are taken)."""
    taken = {num for o in others
             if o.id != b.id and o.room_type_id == rt.id and booking_blocks(o, now)
             and o.check_in < b.check_out and o.check_out > b.check_in
             for num in split_rooms(o.room_numbers)}
    return [num for num in rt.room_list if num not in taken][:b.rooms]


def check_dates(check_in: date, check_out: date, today: date) -> str | None:
    """Why these dates can't be booked, or None. Messages are for the bot's logic, not shown raw."""
    if check_in < today:
        return "check-in is in the past"
    if check_out <= check_in:
        return "check-out must be after check-in"
    return None


def rate_summary(per_night: list[tuple[date, int]]) -> str:
    """'2 nights x Rs 2,500, 3 nights x Rs 3,000' (consecutive nights at one rate are grouped)."""
    groups: list[list[int]] = []
    for _, rate in per_night:
        if groups and groups[-1][0] == rate:
            groups[-1][1] += 1
        else:
            groups.append([rate, 1])
    return ", ".join(f"{n} night{'s' if n != 1 else ''} x Rs {rate:,}" for rate, n in groups)


def fmt_range(start: date, end: date) -> str:
    """'1 Dec to 14 Dec 2026'."""
    return f"{start.day} {start.strftime('%b')} to {end.day} {end.strftime('%b')} {end.year}"

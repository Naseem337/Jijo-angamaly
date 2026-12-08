"""Payments that arrive after our hold ended (owner, 2026-11-27: the hold is 9 minutes, Cashfree links live at least 15).

The sweep closes the link at 9 minutes, but a payment already started on Cashfree's page can still go through. Then
the rooms are checked again: still free -> confirmed as normal (bot.mark_paid). Taken by someone else -> NOT confirmed:
the team is alerted (refund or rebook) and the guest gets the one allowed promise, that the team will contact them.
The old flow.py is not changed; the webhook and check_payment call this in agent mode.
"""

from __future__ import annotations

import logging
from typing import Any

from app.resort.agent import alerts, glimpse
from app.resort.agent.outbox import Outbox

log = logging.getLogger(__name__)

LATE_MARK = "PAID AFTER THE HOLD ENDED, ROOMS NO LONGER FREE: REFUND OR REBOOK"
GUEST_TEXT = ("We received your payment, but the rooms were released. Our team will contact you shortly about it.")


def _booking(bot: Any, booking_id: str, link_id: str) -> Any:
    return (bot.repo.get_booking(booking_id) if booking_id else None) or (
        bot.repo.find_booking_by_link(link_id) if link_id else None)


def rooms_gone(bot: Any, b: Any) -> bool:
    """Every part of the stay is checked: its hold ended (expired / cancelled) and its rooms are no longer free."""
    now = bot.clock.now()
    for x in bot.repo.list_group(b) or [b]:
        rt = bot.repo.get_room_type(x.room_type_id)
        if x.status in ("expired", "cancelled") and rt is not None \
                and bot.repo.free_rooms(rt, x.check_in, x.check_out, now) < x.rooms:
            return True
    return False


def mark_paid(bot: Any, *, booking_id: str = "", link_id: str = "", payment_id: str = "", out: Any = None) -> str:
    """bot.mark_paid, except a late payment whose rooms are gone: paid | already_paid | late_rooms_gone | unknown."""
    b = _booking(bot, booking_id, link_id)
    if b is None:
        return "unknown"
    if b.status in ("paid", "checked_in", "checked_out"):  # a repeat webhook or check: the confirmation is never sent again
        return "already_paid"
    if b.status in ("expired", "cancelled") and rooms_gone(bot, b):
        return _late(bot, b, payment_id, out)
    rec = Outbox(b.guest_phone)  # the old flow's texts and staff alerts are collected here first, then sent or handed over
    outcome = bot.mark_paid(booking_id=b.id, link_id=link_id, payment_id=payment_id, out=rec)
    if outcome == "paid":  # once per payment: the booking confirmation replaces the old 'confirmed' text
        _close_enquiry(bot, b)
        _confirmation(bot, rec, b.id)
    _deliver(bot, rec, out, b)
    return "late_rooms_gone" if outcome == "refund_needed" else outcome


def _close_enquiry(bot: Any, b: Any) -> None:
    """A paid booking closes the guest's enquiry (owner: a paid booking is over). Location, dates, adults, rooms, stay and
    package are cleared, so the next request starts a NEW enquiry. The guest's name and mobile stay (guest record, phone).
    An enquiry for another booking that is still on hold is left alone."""
    from app.resort.agent.state import Enquiry
    enq = Enquiry.load(bot.repo, b.guest_phone)
    other = bot.repo.get_booking(enq.booking_id) if enq.booking_id else None
    if other is not None and other.id != b.id and other.status == "hold":
        return
    Enquiry(language=enq.language, closed_booking=b.id).save(bot.repo, b.guest_phone)


def _confirmation(bot: Any, rec: Outbox, booking_id: str) -> None:
    rec.queue = [i for i in rec.queue if not (i.kind == "text" and i.key == "confirmed")]
    b = bot.repo.get_booking(booking_id)
    rec.prepend_text("glimpse", glimpse.text_or_failure(bot, booking_id, lambda: glimpse.room_text(bot, b)))


def _deliver(bot: Any, rec: Outbox, out: Any, b: Any) -> None:
    """With a turn's outbox the items go into it (sent with the turn). Without one (the payment webhook) they are sent now.
    A text that cannot be sent is never silent: the team is told to message the guest."""
    if out is not None:
        out.queue.extend(rec.queue)
        return
    for item in rec.queue:
        if item.kind == "text":
            try:
                bot.wa.send_text(b.guest_phone, item.text)
            except Exception:
                log.exception("Could not send the %s text to %s", item.key, b.guest_phone[-4:])
                alerts.dev_alert(bot, f"Booking {b.id} is paid, but the text '{item.key}' could not be sent to the guest.")
        elif item.kind == "staff":
            bot.alert_staff(item.text, b.property_id)


def _late(bot: Any, b: Any, payment_id: str, out: Any) -> str:
    fresh = bot.repo.get_booking(b.id) or b
    if LATE_MARK in (fresh.notes or ""):
        return "late_rooms_gone"  # the webhook and our own check both saw it: told once
    fresh.notes = (f"{fresh.notes or ''} {LATE_MARK}").strip()
    fresh.razorpay_payment_id = payment_id or fresh.razorpay_payment_id
    bot.repo.save_booking(fresh)
    guest = fresh.guest_name or "guest"
    alert = (f"Late payment for {guest} ({fresh.guest_phone}), rooms no longer free — refund or rebook. "
             f"Booking {fresh.id}, Rs {fresh.advance}.")
    if out is not None:
        out.staff("staff:late_payment", alert, bot.staff_numbers(fresh.property_id))
        out.text("late_payment", GUEST_TEXT)
        return "late_rooms_gone"
    bot.alert_staff(alert, fresh.property_id)
    from app.resort.agent.outbox import _send_exact
    if not _send_exact(bot, fresh.guest_phone, GUEST_TEXT):
        log.warning("Late payment: the guest %s could not be told", fresh.guest_phone[-4:])
    return "late_rooms_gone"

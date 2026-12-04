"""Cancelling a booking and recording refunds.

The refund itself is money the resort hands back by hand (cash, UPI, bank transfer, or a Razorpay refund done in
Razorpay's own dashboard): this module only records it, so the folio and the collection report stay right.
"""

from __future__ import annotations

from datetime import date, datetime

from app.core.clock import IST
from app.resort.db import ResortRepo
from app.resort.models import Booking, Property, Refund

REFUND_METHODS = {"cash": "Cash", "upi": "UPI", "bank_transfer": "Bank transfer",
                  "online": "Online (refunded in Razorpay)"}
NEEDS_REF = ("upi", "bank_transfer")


class RefundError(ValueError):
    """Bad cancellation / refund details; the text is shown to staff."""


def refundable(b: Booking, refunds: list[Refund]) -> int:
    """Paid money not yet handed back."""
    return max(b.paid_amount - sum(r.amount for r in refunds), 0)


def suggested_refund(prop: Property | None, b: Booking, today: date,
                     refunds: list[Refund] | None = None) -> tuple[int, int] | tuple[None, None]:
    """(percent of the paid amount, rupees) the cancellation policy gives back, from the days left before check-in.
    A row is either a retention charge on the TOTAL booking amount (the owner's policy, 2026-11-18:
    {"days_before": 7, "retention_pct": 10}) or, in older data, a refund % of what was paid.
    (None, None) = no cancellation tiers are saved for this booking: no suggestion is made (never a guessed 0%)."""
    if not policy_rows(prop, b):
        return None, None
    left = refundable(b, refunds or [])
    row = policy_row(prop, b, today)
    if row is None:
        return 0, 0  # the policy is saved, but no tier applies today (e.g. after check-in): nothing is given back
    if "retention_pct" in row:
        kept = round(b.total * max(0, min(100, int(row["retention_pct"]))) / 100)
        amount = max(0, min(b.paid_amount - kept, left))
        return (round(100 * amount / b.paid_amount) if b.paid_amount else 0), amount
    pct = max(0, min(100, int(row.get("refund_pct", 0))))
    return pct, min(round(b.paid_amount * pct / 100), left)


def policy_rows(prop: Property | None, b: Booking) -> list[dict]:
    """The cancellation tiers that apply to THIS booking: the copy saved when it was booked (b.terms), or for bookings
    stored before terms were recorded, the property's current tiers. Longest notice first."""
    if "cancel_policy" in (b.terms or {}):
        source = b.terms["cancel_policy"] or []
    else:
        source = prop.cancel_policy if prop else []
    return sorted((r for r in source if isinstance(r, dict)), key=lambda r: -int(r.get("days_before", 0)))


def policy_row(prop: Property | None, b: Booking, today: date) -> dict | None:
    """The cancellation-policy row that applies today: the first whose days_before <= days left before check-in."""
    days_left = (b.check_in - today).days
    return next((r for r in policy_rows(prop, b) if days_left >= int(r.get("days_before", 0))), None)


def cancellation_terms(prop: Property | None, b: Booking, today: date) -> dict:
    """What cancelling this booking today would cost, for the bot to tell the guest (never decided by the AI)."""
    row = policy_row(prop, b, today)
    if row is None or "retention_pct" not in row:
        return {}
    pct = int(row["retention_pct"])
    kept = round(b.total * pct / 100)
    return {"retention_pct": pct, "retention_amount": kept, "refund_of_paid": max(0, b.paid_amount - kept),
            "days_before_check_in": (b.check_in - today).days}


def record_refund(repo: ResortRepo, b: Booking, *, amount: int, method: str, ref: str = "", note: str = "",
                  by: str = "", now: datetime) -> Refund:
    if method not in REFUND_METHODS:
        raise RefundError("Choose how the refund was paid")
    if amount < 1:
        raise RefundError("Enter the refund amount")
    left = refundable(b, repo.list_refunds(b.id))
    if amount > left:
        raise RefundError(f"Only {left:,} rupees can still be refunded on this booking")
    ref = ref.strip()
    if method in NEEDS_REF and not ref:
        raise RefundError(f"Enter the {REFUND_METHODS[method]} reference / transaction id")
    return repo.add_refund(Refund(b.id, amount, now, method, ref or f"RFND-{b.id}-{len(repo.list_refunds(b.id)) + 1}",
                                  note.strip(), by))


def cancel_booking(repo: ResortRepo, b: Booking, *, reason: str, refund_amount: int = 0, method: str = "cash",
                   ref: str = "", note: str = "", by: str = "", now: datetime) -> Refund | None:
    """Cancel (rooms are freed because a cancelled booking blocks nothing) and record the refund, if any."""
    if b.status == "cancelled":
        raise RefundError("This booking is already cancelled")
    if b.status in ("checked_in", "checked_out"):
        raise RefundError("The guest has checked in: check them out instead of cancelling")
    if not reason.strip():
        raise RefundError("Write the reason for cancelling")
    refund = record_refund(repo, b, amount=refund_amount, method=method, ref=ref, note=note, by=by,
                           now=now) if refund_amount > 0 else None
    b.status = "cancelled"
    b.cancel_reason = reason.strip()
    stamp = now.astimezone(IST).strftime("%d %b %H:%M")
    b.notes = (b.notes + f"\n[{stamp}] Cancelled by {by or 'staff'}: {reason.strip()}").strip()
    repo.save_booking(b)
    return refund

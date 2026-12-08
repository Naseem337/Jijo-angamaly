"""The enquiry summary's price breakdown: one row per room type (rooms x per-room nightly rate x nights = rent), extra
beds on their own row, GST as the remainder when it is positive, then the total, the advance and the balance. Every
figure comes from the same backend quote as the total, so the rows always add up to it."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from app.resort import availability as av
from app.resort.models import RateRule
from test_bot import world  # noqa: F401  (fixture)

CI, CO = date(2026, 11, 10), date(2026, 11, 12)


def breakdown(w, parts, *, beds=0, ci=CI, co=CO, prop=None):
    """(summary text, total, advance) for [(room_type, rooms), ...] the way the bot builds it: backend quotes per
    room type, the extra beds on the first one, the summary from the same figures."""
    prop = prop or w.p1
    quotes = [av.quote(prop, rt, w.repo.list_rate_rules(rt.id), ci, co, n, beds if i == 0 else 0)
              for i, (rt, n) in enumerate(parts)]
    total, advance = sum(q.total for q in quotes), sum(q.advance for q in quotes)
    cats = [w.bot._room_category(prop, rt, ci, co, n, 2) for rt, n in parts]
    text = w.bot._summary_text(prop, parts[0][0], sum(n for _, n in parts), beds, ci, co, quotes[0], 2,
                               total=total, advance=advance, categories=cats)
    return text, total, advance


def test_one_room_type_shows_rooms_rate_nights_and_rent(world):
    text, total, _ = breakdown(world, [(world.deluxe, 2)])
    assert "Deluxe - 2 Rooms x 4,000/Night x 2 Nights = 16,000" in text.splitlines()
    assert f"Total Cost - {total:,}" in text and "Room Cost" not in text


def test_each_room_type_is_its_own_line_with_its_own_count_and_rate(world):
    text, total, _ = breakdown(world, [(world.deluxe, 1), (world.family, 2)])
    lines = text.splitlines()
    assert "Deluxe - 1 Room x 4,000/Night x 2 Nights = 8,000" in lines
    assert "Family Suite - 2 Rooms x 8,000/Night x 2 Nights = 32,000" in lines
    assert total == 40000 and "Total Cost - 40,000" in lines


def test_extra_beds_are_their_own_row_with_quantity_rate_and_nights(world):
    text, total, _ = breakdown(world, [(world.deluxe, 1)], beds=2)
    lines = text.splitlines()
    assert "Deluxe - 1 Room x 4,000/Night x 2 Nights = 8,000" in lines
    assert "2 Extra Beds x 500/Night x 2 Nights = 2,000" in lines
    assert total == 10000 and "Total Cost - 10,000" in lines


def test_one_night_and_one_room_use_singular_words(world):
    text, total, _ = breakdown(world, [(world.deluxe, 1)], beds=1, ci=date(2026, 11, 10), co=date(2026, 11, 11))
    lines = text.splitlines()
    assert "Deluxe - 1 Room x 4,000/Night x 1 Night = 4,000" in lines
    assert "1 Extra Bed x 500/Night x 1 Night = 500" in lines and total == 4500


def test_a_room_whose_rate_changes_in_the_stay_shows_its_rent_without_one_made_up_rate(world):
    world.repo.save_rate_rule(RateRule(world.deluxe.id, date(2026, 11, 11), date(2026, 11, 11), 5000))
    text, total, _ = breakdown(world, [(world.deluxe, 1)])
    assert "Deluxe - 1 Room, rates vary by night = 9,000" in text.splitlines() and total == 9000
    assert "/Night" not in text.split("Deluxe")[1].splitlines()[0]


def test_gst_is_its_own_row_and_the_total_includes_it(world):
    prop = replace(world.p1, gst_pct=18)
    text, total, advance = breakdown(world, [(world.deluxe, 1)], prop=prop)
    lines = text.splitlines()
    assert "Deluxe - 1 Room x 4,000/Night x 2 Nights = 8,000" in lines and "GST - 1,440" in lines
    assert total == 9440 and "Total Cost - 9,440" in lines and advance == 4720
    assert "Pay - 4,720" in lines and "Balance can be paid during the time of check in." in lines


def test_the_rows_add_up_to_the_backend_total_with_beds_gst_and_two_room_types(world):
    prop = replace(world.p1, gst_pct=18)
    text, total, advance = breakdown(world, [(world.deluxe, 1), (world.family, 1)], beds=1, prop=prop)
    lines = text.splitlines()
    shown = sum(int(line.rsplit("= ", 1)[1].replace(",", "")) for line in lines if " = " in line)
    gst = int(next(line for line in lines if line.startswith("GST - ")).split(" - ")[1].replace(",", ""))
    assert shown + gst == total == int(next(line for line in lines if line.startswith("Total Cost - "))
                                       .split(" - ")[1].replace(",", ""))
    assert f"Pay - {advance:,}" in lines and advance == 5310 + 9440


def test_without_a_breakdown_the_single_room_line_is_kept(world):
    q = av.quote(world.p1, world.deluxe, world.repo.list_rate_rules(world.deluxe.id), CI, CO, 1)
    text = world.bot._summary_text(world.p1, world.deluxe, 1, 0, CI, CO, q, 2)
    assert "Room Cost - 4,000/Night" in text.splitlines() and f"Total Cost - {q.total:,}" in text


def test_a_breakdown_that_does_not_reconcile_falls_back_to_the_single_room_line(world):
    q = av.quote(world.p1, world.deluxe, world.repo.list_rate_rules(world.deluxe.id), CI, CO, 1)
    cat = world.bot._room_category(world.p1, world.deluxe, CI, CO, 1, 2)
    cat["rent"] = q.total + 1000  # the rent is more than the backend total: never show such rows
    text = world.bot._summary_text(world.p1, world.deluxe, 1, 0, CI, CO, q, 2, categories=[cat])
    assert "Room Cost - 4,000/Night" in text.splitlines() and "rates" not in text

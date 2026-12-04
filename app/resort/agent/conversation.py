"""Where the guest's current conversation begins (live test 2026-11-25: 'hi' got 'Hi.' and 'hello' got 'Sure.').

A NEW conversation starts:
  - after 'restart' or a confirmed booking (both store RESTART_MARK in the chat log), or
  - after GAP (12 hours) with no message either way.
Pure code on the chat log's timestamps and the exact marker row: guest words never decide it.

The boundary is also stored per guest in the chat state (key `agent_conv`: when the conversation started and why), so it
can be read without the chat log (dashboard, logs).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.resort.chat import RESTART_MARK

GAP = timedelta(hours=12)
STATE_KEY = "agent_conv"
RESTARTED_KEY = "restarted_at"  # when the guest last sent 'restart' (gate.py): nothing before it reaches the AI


def start_index(rows: list[Any]) -> int:
    """Index of the first row of the current conversation in `rows` (oldest first)."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].text == RESTART_MARK:
            return i + 1
        if i and rows[i].at - rows[i - 1].at >= GAP:
            return i
    return 0


def _reason(rows: list[Any], i: int) -> str:
    if i == 0:
        return "first"
    if rows[i - 1].text == RESTART_MARK:
        return "restart"  # 'restart' or a confirmed booking
    return "gap"


def current(bot: Any, phone: str, limit: int = 200) -> list[Any]:
    """The rows of the current conversation (the marker itself excluded)."""
    rows = bot.repo.list_chat(phone, limit=limit)
    return [m for m in rows[start_index(rows):] if m.text != RESTART_MARK]


def we_spoke(bot: Any, phone: str) -> bool:
    """We already wrote to the guest in this conversation: a 'hi' now is a mid-conversation hello."""
    return any(m.direction == "out" for m in current(bot, phone))


def remember(bot: Any, phone: str) -> dict[str, Any]:
    """Store where the current conversation began ({started_at, reason}) in the guest's state; returns it."""
    rows = bot.repo.list_chat(phone, limit=200)
    i = start_index(rows)
    first = next((m for m in rows[i:] if m.text != RESTART_MARK), None)
    conv = {"started_at": first.at.isoformat() if first is not None else bot.clock.now().isoformat(),
            "reason": _reason(rows, i)}
    state = bot.repo.get_state(phone)
    if state.get(STATE_KEY) != conv:
        state[STATE_KEY] = conv
        bot.repo.set_state(phone, state)
    return conv


# ------------------------------------------------------------------ an emergency (2026-11-28)

EMERGENCY_KEY = "emergency"


def set_emergency(bot: Any, phone: str, note: str | None) -> None:
    """Mark an emergency as active in the current conversation (note = what was reported), or clear it (None). It ends
    by itself with the conversation (a restart or a 12 h gap), like the enquiry."""
    state = bot.repo.get_state(phone)
    if note is None:
        state.pop(EMERGENCY_KEY, None)
    else:
        conv = (state.get(STATE_KEY) or {}).get("started_at")
        state[EMERGENCY_KEY] = {"conv": conv, "note": note[:200], "at": bot.clock.now().isoformat()}
    bot.repo.set_state(phone, state)


def emergency_note(bot: Any, phone: str) -> str | None:
    """What was reported, when an emergency is active in THIS conversation; else None."""
    state = bot.repo.get_state(phone)
    em = state.get(EMERGENCY_KEY) or {}
    if em and em.get("conv") == (state.get(STATE_KEY) or {}).get("started_at"):
        return em.get("note") or "an emergency"
    return None


# ------------------------------------------------------------------ 'restart' (live bug 2026-11-25)


def restarted_at(bot: Any, phone: str) -> datetime | None:
    """When this guest last sent 'restart', or None. Read from the guest's state (gate.py stores it)."""
    raw = bot.repo.get_state(phone).get(RESTARTED_KEY)
    try:
        return datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None


def after_restart(rows: list[Any]) -> list[Any]:
    """The rows after the newest RESTART_MARK (all rows when there is none)."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].text == RESTART_MARK:
            return rows[i + 1:]
    return rows


def since_restart(bot: Any, phone: str, rows: list[Any]) -> list[Any]:
    """`rows` without anything from before the guest's last 'restart': cut at the restart's own mark row (the newest
    RESTART_MARK logged at or before `restarted_at`; a confirmed booking's later mark is not it). By position, so
    messages in the same second as the restart are cut too."""
    since = restarted_at(bot, phone)
    if since is None:
        return rows
    marks = [i for i, m in enumerate(rows) if m.text == RESTART_MARK and m.at <= since]
    if marks:
        return rows[marks[-1] + 1:]
    return [m for m in rows if m.at > since]  # the mark is not among these rows: only what came after it

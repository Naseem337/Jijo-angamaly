"""Two alert channels, never mixed (owner, 2026-12-07).

    DEV ALERT  -> the developer numbers only (env DEVELOPER_ALERT_PHONES, comma separated). Technical: the exact error,
                  the file and the function. For AI errors, AI down, payment link create / cancel / webhook errors,
                  signature failures and database errors. With no developer number set, it is logged only.
    ⚠️ Booking alert -> the property's owner and staff numbers only (bot.alert_staff). Plain words: rooms, cottages,
                  availability, booking state. No error text, no technical words.

Each alert goes to one channel only. Nothing here decides what a guest means.
"""

from __future__ import annotations

import logging
import os
import traceback
from typing import Any

from app.core.phone import try_normalize_phone

log = logging.getLogger(__name__)

DEV_HEADING = "DEV ALERT"
OWNER_HEADING = "⚠️ Booking alert"


def developer_numbers() -> list[str]:
    """DEVELOPER_ALERT_PHONES: the developer's WhatsApp numbers (never the owner's)."""
    raw = os.environ.get("DEVELOPER_ALERT_PHONES", "")
    out = []
    for item in raw.split(","):
        if item.strip() and (number := try_normalize_phone(item.strip())):
            out.append(number)
    return list(dict.fromkeys(out))


def where_of(exc: BaseException) -> tuple[str, str]:
    """(file, function) of the line where the exception was raised, from its traceback."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown", "unknown"
    last = frames[-1]
    return os.path.basename(last.filename), last.name


def dev_text(exc_or_error: BaseException | str, where: tuple[str, str] | None = None) -> str:
    if isinstance(exc_or_error, BaseException):
        file, func = where or where_of(exc_or_error)
        error = f"{type(exc_or_error).__name__}: {exc_or_error}"
    else:
        file, func = where or ("unknown", "unknown")
        error = exc_or_error
    return f"{DEV_HEADING}\nFile: {file}\nFunction: {func}\nError: {error}"


def dev_alert(bot: Any, exc_or_error: BaseException | str, *, dry_run: bool = False) -> None:
    """Send the developer alert to the developer numbers only. Never raises."""
    text = dev_text(exc_or_error)
    log.error("%s", text.replace("\n", " | "))
    if dry_run:
        return
    for number in developer_numbers():
        try:
            bot.wa.send_text(number, text)
        except Exception as exc:  # a failed alert is logged, never raised into the guest's turn
            log.warning("Developer alert to ...%s failed: %s", number[-4:], exc)


def owner_text(body: str) -> str:
    """The owner/staff text: the fixed heading, then the plain body."""
    return f"{OWNER_HEADING}\n{body}"


def owner_alert(bot: Any, property_id: str | None, body: str) -> None:
    """The owner and staff numbers of the property only (bot.alert_staff)."""
    bot.alert_staff(owner_text(body), property_id)

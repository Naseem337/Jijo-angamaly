"""Starter setup: the owner's login only. No property, room, rate, package or capacity is created here.

Every business value (properties, room categories, accommodation types, prices, advance percentages, policies, times,
packages, itineraries) is entered by the owner in the dashboard and stored in the database. A fresh install therefore
has no business data at all, and an existing database is never changed by this function.

Used by scripts/seed_resort.py and, on hosts whose disk is wiped, at startup when RESORT_AUTO_SEED=1.
"""

from __future__ import annotations

import os
import secrets

from app.resort.db import ResortRepo, check_password, hash_password
from app.resort.models import DashboardUser

# Technical constant (login identity), not a business value. The owner may set RESORT_OWNER_EMAIL.
DEFAULT_OWNER_EMAIL = "owner@resort.local"


def seed(repo: ResortRepo) -> list[str]:
    """Creates or updates the owner login only. Returns human-readable lines (the password is shown once, if generated)."""
    out: list[str] = []
    email = (os.environ.get("RESORT_OWNER_EMAIL") or DEFAULT_OWNER_EMAIL).strip().lower()
    given = os.environ.get("RESORT_OWNER_PASSWORD")
    owner = repo.get_user(email)
    if owner is None:
        password = given or secrets.token_urlsafe(9)
        repo.save_user(DashboardUser(email, hash_password(password), role="owner",
                                      name="Owner" if email == DEFAULT_OWNER_EMAIL else email.split("@")[0].capitalize()))
        out.append(f"Owner login: {email}  password: {'(from RESORT_OWNER_PASSWORD)' if given else password}"
                   "  (shown once; change it in the dashboard)")
    elif given and not check_password(given, owner.password_hash):  # the setting is the source of truth
        owner.password_hash = hash_password(given)
        repo.save_user(owner)
        out.append(f"Owner password for {email} updated from RESORT_OWNER_PASSWORD.")
    else:
        out.append("Owner user already exists.")
    if not repo.list_properties(active_only=False):
        out.append("No properties yet: add your property in the dashboard (Properties > New).")
    return out

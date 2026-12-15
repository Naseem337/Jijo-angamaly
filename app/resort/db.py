"""ResortRepo: storage for the resort bot and its dashboard: SQLite (laptop, tests) or PostgreSQL (Railway).

One class, plain SQL in the SQLite dialect; app/resort/pgdb.py translates it for Postgres. `open_repo()` picks the
database: RESORT_DATABASE_URL (Postgres) when set, else the SQLite file at RESORT_DB_PATH. `create_hold` is the only place a booking is created: it checks the free
rooms and inserts inside one BEGIN IMMEDIATE transaction, so two guests can't get the same room.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.resort import pgdb
from app.resort.availability import allocate_rooms, free_units
from app.resort.models import (BLOCKING, Booking, new_id, Charge, ChatMessage, DashboardUser, Guest, IdProof, Property,
                               RateRule, Refund, RoomType)

log = logging.getLogger(__name__)


class SoldOut(Exception):
    """Not enough free rooms any more (someone else took them)."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS properties (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_types (id TEXT PRIMARY KEY, property_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rate_rules (id TEXT PRIMARY KEY, room_type_id TEXT NOT NULL,
    start TEXT NOT NULL, "end" TEXT NOT NULL, rate INTEGER NOT NULL, label TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY, property_id TEXT NOT NULL, room_type_id TEXT NOT NULL, guest_phone TEXT NOT NULL,
    guest_name TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT 'en',
    check_in TEXT NOT NULL, check_out TEXT NOT NULL, adults INTEGER NOT NULL, children INTEGER NOT NULL,
    rooms INTEGER NOT NULL, total INTEGER NOT NULL, advance INTEGER NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, hold_expires_at TEXT, paid_at TEXT,
    payment_link_id TEXT NOT NULL DEFAULT '', payment_link_url TEXT NOT NULL DEFAULT '',
    razorpay_payment_id TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    payment_method TEXT NOT NULL DEFAULT '', payment_ref TEXT NOT NULL DEFAULT '', amount_paid INTEGER NOT NULL DEFAULT 0,
    payment_note TEXT NOT NULL DEFAULT '', received_by TEXT NOT NULL DEFAULT '',
    checked_in_at TEXT, checked_out_at TEXT, room_numbers TEXT NOT NULL DEFAULT '', cancel_reason TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS bookings_room ON bookings(room_type_id, status);
CREATE INDEX IF NOT EXISTS bookings_phone ON bookings(guest_phone);
CREATE TABLE IF NOT EXISTS guests (phone TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en', offers_consent INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT, last_seen TEXT, notes TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL,
    direction TEXT NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'text');
CREATE INDEX IF NOT EXISTS chat_phone ON chat(phone, id);
CREATE TABLE IF NOT EXISTS chat_state (phone TEXT PRIMARY KEY, data TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
    paused_at TEXT);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo_sends (wamid TEXT PRIMARY KEY, phone TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
  property_id TEXT NOT NULL, room_type_id TEXT NOT NULL, room_number TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS charges (id TEXT PRIMARY KEY, booking_id TEXT NOT NULL, description TEXT NOT NULL,
    amount INTEGER NOT NULL, at TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'other', added_by TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS refunds (id TEXT PRIMARY KEY, booking_id TEXT NOT NULL, amount INTEGER NOT NULL, at TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'cash', ref TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', "by" TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS id_proofs (id TEXT PRIMARY KEY, booking_id TEXT NOT NULL, guest_no INTEGER NOT NULL,
    id_type TEXT NOT NULL, received_at TEXT NOT NULL, last4 TEXT NOT NULL DEFAULT '', mime TEXT NOT NULL DEFAULT '',
    data BLOB, status TEXT NOT NULL DEFAULT 'received', verified_by TEXT NOT NULL DEFAULT '', delete_after TEXT);
CREATE INDEX IF NOT EXISTS id_proofs_booking ON id_proofs(booking_id);
CREATE TABLE IF NOT EXISTS photo_info (ref TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', sha TEXT NOT NULL DEFAULT '',
    common INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS package_bookings (id TEXT PRIMARY KEY, property_id TEXT NOT NULL, stay_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('hold', 'paid', 'expired', 'failed', 'cancelled')),
    check_in TEXT NOT NULL, check_out TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS package_bookings_stay ON package_bookings (property_id, stay_id, check_in, check_out);
CREATE TABLE IF NOT EXISTS package_leases (key TEXT PRIMARY KEY, token TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS package_alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, property_id TEXT NOT NULL,
    booking_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '', at TEXT NOT NULL);
"""

# Columns added after a table was first made: added to an older database on start.
LATER_COLUMNS = (
    *(("bookings", col, ddl) for col, ddl in (
        ("payment_method", "TEXT NOT NULL DEFAULT ''"), ("payment_ref", "TEXT NOT NULL DEFAULT ''"),
        ("amount_paid", "INTEGER NOT NULL DEFAULT 0"), ("payment_note", "TEXT NOT NULL DEFAULT ''"),
        ("received_by", "TEXT NOT NULL DEFAULT ''"), ("checked_in_at", "TEXT"), ("checked_out_at", "TEXT"),
        ("room_numbers", "TEXT NOT NULL DEFAULT ''"), ("cancel_reason", "TEXT NOT NULL DEFAULT ''"),
        ("group_id", "TEXT NOT NULL DEFAULT ''"), ("advance_pct", "INTEGER NOT NULL DEFAULT 0"),
        ("terms", "TEXT NOT NULL DEFAULT '{}'"))),
    ("chat", "wamid", "TEXT NOT NULL DEFAULT ''"),
    ("package_bookings", "phone", "TEXT NOT NULL DEFAULT ''"),
    # a companion's booking (its own enquiry, after a paid booking) gets its own column, so the open-booking index can
    # tell it apart from the guest's booking for the same dates ('' = not a companion)
    ("package_bookings", "companion_of", "TEXT NOT NULL DEFAULT ''"),
    ("photo_info", "caption", "TEXT NOT NULL DEFAULT ''"),  # owner's caption
)
# At most one open (held or paid) package booking per guest, stay and dates: the database refuses a second one,
# whatever process asks.
PACKAGE_OPEN_ONCE = ("CREATE UNIQUE INDEX package_open_once ON package_bookings "
                     "(property_id, phone, stay_id, check_in, check_out, companion_of) WHERE status IN ('hold', 'paid')")

LEASE_TTL = 120  # seconds: a lease whose holder died is taken over after this (the holder's work takes far less)


class PackagesConflict(RuntimeError):
    """The package data changed after the form was loaded: the save was refused and nothing was written."""


class LeaseBusy(RuntimeError):
    """Another request (in this process or another one) holds the lease for this booking or guest."""


class DuplicatePackageBooking(RuntimeError):
    """The guest already has an open package booking for these stay dates (the database refuses a second one)."""


class LeaseLost(RuntimeError):
    """This request no longer owns the lease: it expired, or another request took it. Nothing may be changed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)  # real time: leases are about other processes, not the bot's test clock


class Lease:
    """A lease this request holds. The token is the owner: only the holder of the current token can extend, check or
    release the row. `beat()` extends it, `check()` proves it is still ours, and `lost` is set once it is not."""

    def __init__(self, repo: ResortRepo, key: str, token: str, ttl_s: int) -> None:
        self.repo, self.key, self.token, self.ttl_s = repo, key, token, ttl_s
        self.lost = False

    def beat(self) -> bool:
        """Extend the lease. False (and lost) when another owner holds the row now."""
        if self.lost:
            return False
        expires = (_now() + timedelta(seconds=self.ttl_s)).isoformat()
        with self.repo._tx() as db:
            ok = db.execute("UPDATE package_leases SET expires_at=? WHERE key=? AND token=?",
                            (expires, self.key, self.token)).rowcount == 1
        if not ok:
            self.lost = True
        return ok

    def check(self) -> None:
        """Raise LeaseLost unless this request still owns a live lease."""
        if self.lost:
            raise LeaseLost(f"lease {self.key} was lost")
        row = self.repo._one("SELECT token, expires_at FROM package_leases WHERE key=?", (self.key,))
        if row is None or row["token"] != self.token or row["expires_at"] <= _now().isoformat():
            self.lost = True
            raise LeaseLost(f"lease {self.key} is no longer held by this request")

    def release(self) -> None:
        """Delete the row only while it is still this owner's (a stale owner never removes a newer lease)."""
        with self.repo._tx() as db:
            db.execute("DELETE FROM package_leases WHERE key=? AND token=?", (self.key, self.token))


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


OWNER_RULE_ADULT_AGE = 6  # the owner's rule (2026-11-24): adults are persons above 6 years. Kept once, then editable.
OWNER_RULE_ADULTS_PER_ROOM = 2  # the room rule the code had before it was saved per room (default 2 adults per room)
OWNER_PRICING_BASIS = "room"  # the charge every property had before the owner could choose (per room per night)


def _keep_owner_rules_once(repo: "ResortRepo") -> None:
    """Existing data only: a setting the code used to assume is written once into each row that lacks the key, so the
    current bookings and rooms keep their behaviour. A row that has the key (saved by the owner, even blank) is never
    changed, and a fresh database has no rows, so nothing is written there."""
    with repo._tx() as db:
        for row in db.execute("SELECT id, data FROM properties").fetchall():
            data = json.loads(row["data"])
            if "adult_min_age" not in data:
                data["adult_min_age"] = OWNER_RULE_ADULT_AGE
                db.execute("UPDATE properties SET data=? WHERE id=?", (json.dumps(data), row["id"]))
            if "pricing_basis" not in data:  # the charge that was in force before the option existed: per room
                data["pricing_basis"] = OWNER_PRICING_BASIS
                db.execute("UPDATE properties SET data=? WHERE id=?", (json.dumps(data), row["id"]))
        for row in db.execute("SELECT id, data FROM room_types").fetchall():
            data = json.loads(row["data"])
            if "adults_per_room_default" not in data and isinstance(data.get("max_occupancy"), int):
                data["adults_per_room_default"] = min(OWNER_RULE_ADULTS_PER_ROOM, data["max_occupancy"])
                db.execute("UPDATE room_types SET data=? WHERE id=?", (json.dumps(data), row["id"]))


def _terms_of_property(db: sqlite3.Connection, property_id: str) -> dict:
    """The property's current terms, copied into a new booking so later edits never change it."""
    row = db.execute("SELECT data FROM properties WHERE id=?", (property_id,)).fetchone()
    if row is None:
        return {}
    data = json.loads(row["data"])
    return {"checkin_time": data.get("checkin_time", ""), "checkout_time": data.get("checkout_time", ""),
            "cancel_policy": data.get("cancel_policy", [])}


def _booking(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"], property_id=row["property_id"], room_type_id=row["room_type_id"],
        guest_phone=row["guest_phone"], guest_name=row["guest_name"], language=row["language"],
        check_in=date.fromisoformat(row["check_in"]), check_out=date.fromisoformat(row["check_out"]),
        adults=row["adults"], children=row["children"], rooms=row["rooms"], total=row["total"],
        advance=row["advance"], status=row["status"], created_at=_dt(row["created_at"]),  # type: ignore[arg-type]
        hold_expires_at=_dt(row["hold_expires_at"]), paid_at=_dt(row["paid_at"]),
        payment_link_id=row["payment_link_id"], payment_link_url=row["payment_link_url"],
        razorpay_payment_id=row["razorpay_payment_id"], payment_method=row["payment_method"],
        payment_ref=row["payment_ref"], amount_paid=row["amount_paid"], payment_note=row["payment_note"],
        received_by=row["received_by"], checked_in_at=_dt(row["checked_in_at"]),
        checked_out_at=_dt(row["checked_out_at"]), room_numbers=row["room_numbers"], group_id=row["group_id"],
        advance_pct=row["advance_pct"], terms=json.loads(row["terms"] or "{}"),
        cancel_reason=row["cancel_reason"], notes=row["notes"])


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
    return f"{salt}${digest}"


def check_password(password: str, stored: str) -> bool:
    salt, _, _ = stored.partition("$")
    return hmac.compare_digest(hash_password(password, salt), stored)


class ResortRepo:
    def __init__(self, path: Path | str, *, url: str | None = None, schema: str | None = None) -> None:
        """path: the SQLite file. url: a PostgreSQL URL instead (path then only names the folder for photos and logs);
        schema: a Postgres schema to use (tests)."""
        self._lock = threading.RLock()
        self._tls = threading.local()  # the leases this thread holds (see guard)
        self.path = str(path)
        self.backend = "postgres" if url else "sqlite"
        if url:
            self._db: Any = pgdb.PgConnection(url, schema)
            self._db.executescript(SCHEMA)
            for table in pgdb.SEQ_TABLES:  # Postgres has no rowid: "ORDER BY rowid" reads this column instead
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS seq BIGINT GENERATED BY DEFAULT AS IDENTITY")
            for table, col, ddl in LATER_COLUMNS:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
            self._db.execute("CREATE INDEX IF NOT EXISTS chat_wamid ON chat(wamid)")
            self._db.execute(PACKAGE_OPEN_ONCE.replace("INDEX package_open_once", "INDEX IF NOT EXISTS package_open_once"))
            _keep_owner_rules_once(self)
            self._share_room_type_photos()
            return
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        for table, col, ddl in LATER_COLUMNS:
            if col not in {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}:  # an older database
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self._db.execute("CREATE INDEX IF NOT EXISTS chat_wamid ON chat(wamid)")
        _keep_owner_rules_once(self)
        old = self._db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='package_open_once'").fetchone()
        if old is None or "companion_of" not in (old["sql"] or ""):  # rebuilt once, with the companion column in the key
            self._db.execute("DROP INDEX IF EXISTS package_open_once")
            self._db.execute(PACKAGE_OPEN_ONCE)
        self._share_room_type_photos()

    def reopen(self) -> "ResortRepo":
        """A second connection to the same database (as another process would have)."""
        if self.backend == "postgres":
            return ResortRepo(self.path, url=self._db._url, schema=self._db._schema)
        return ResortRepo(self.path)

    def _share_room_type_photos(self) -> None:
        """Once (owner, 2026-11-27): a photo that is in EVERY room number of a room type (same id, file name or file)
        moves to the type's shared photos (RoomType.photo_urls) once, and the per-number copies are removed from the
        lists. Nothing else changes; no file is deleted."""
        mark = "migration:shared_room_photos"
        if self._db.execute("SELECT 1 FROM events WHERE id=?", (mark,)).fetchone():
            return
        from app.resort import photo_dups as pd
        info = self.photo_infos()
        for row in self._db.execute("SELECT id, data FROM room_types").fetchall():
            data = json.loads(row["data"])
            numbers = [n for n in data.get("room_list") or []]
            own = {n: list((data.get("number_photos") or {}).get(n) or []) for n in numbers}
            if len(numbers) < 2 or not all(own.values()):
                continue
            for ref in [*own[numbers[0]], *(r for n in numbers for r in own[n])]:
                if ref not in info or not info[ref].get("sha"):
                    sha = pd.sha_of_file(ref)
                    info[ref] = {**info.get(ref, {"name": "", "common": False}), "sha": sha}
            shared = list(data.get("photo_urls") or [])
            moved = 0
            for ref in list(own[numbers[0]]):
                mine = pd.keys(ref, info)
                if not all(any(pd.keys(r, info) & mine for r in own[n]) for n in numbers[1:]):
                    continue
                if not any(pd.keys(r, info) & mine for r in shared):
                    shared.append(ref)
                    moved += 1
                for n in numbers:
                    own[n] = [r for r in own[n] if not (pd.keys(r, info) & mine)]
            if moved:
                data["photo_urls"] = shared
                data["number_photos"] = {**(data.get("number_photos") or {}), **own}
                self._db.execute("UPDATE room_types SET data=? WHERE id=?",
                                 (json.dumps(data, ensure_ascii=False), row["id"]))
                log.warning("shared photos: %s moved %d photo(s) to 'all rooms of this type'", data.get("name"), moved)
        self._db.execute("INSERT INTO events(id, at) VALUES(?, ?) ON CONFLICT(id) DO NOTHING",
                         (mark, datetime.now(timezone.utc).isoformat()))

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self.backend == "postgres":
                self._db.begin()  # + a database-wide lock: one writer at a time, as BEGIN IMMEDIATE gives in SQLite
            else:
                self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _run(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)

    # ------------------------------------------------------------------ properties

    def save_property(self, p: Property) -> Property:
        """Saves the whole property. Its package content is only changed by a save made from the current version
        (see save_package_doc): a stale copy of the property can never overwrite newer package data."""
        with self._tx():
            row = self._db.execute("SELECT data FROM properties WHERE id=?", (p.id,)).fetchone()
            if row is not None:
                stored = json.loads(row["data"])
                stored_version = int(stored.get("packages_version", 0))
                if p.packages_version != stored_version:  # loaded before the latest package save: keep the stored packages
                    p.packages, p.packages_version = stored.get("packages") or {}, stored_version
                elif p.packages != (stored.get("packages") or {}):
                    p.packages_version = stored_version + 1
            self._db.execute("INSERT INTO properties(id, data) VALUES(?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                             (p.id, json.dumps(p.__dict__, ensure_ascii=False)))
        return p

    def save_package_doc(self, property_id: str, doc: dict, expected_version: int) -> int:
        """Compare-and-swap for the package content: written only when the stored version is still `expected_version`.
        One transaction (BEGIN IMMEDIATE): either the whole new content is saved, or PackagesConflict and nothing changes."""
        with self._tx():
            row = self._db.execute("SELECT data FROM properties WHERE id=?", (property_id,)).fetchone()
            if row is None:
                raise KeyError(property_id)
            stored = json.loads(row["data"])
            current = int(stored.get("packages_version", 0))
            if current != expected_version:
                raise PackagesConflict(f"stored version {current}, form version {expected_version}")
            stored["packages"], stored["packages_version"] = doc, current + 1
            self._db.execute("UPDATE properties SET data=? WHERE id=?", (json.dumps(stored, ensure_ascii=False), property_id))
        return current + 1

    def get_property(self, property_id: str) -> Property | None:
        row = self._one("SELECT data FROM properties WHERE id=?", (property_id,))
        return Property(**json.loads(row["data"])) if row else None

    def list_properties(self, active_only: bool = True) -> list[Property]:
        props = [Property(**json.loads(r["data"])) for r in self._all("SELECT data FROM properties ORDER BY rowid")]
        return [p for p in props if p.active or not active_only]

    def delete_property(self, property_id: str) -> None:
        for rt in self.list_room_types(property_id, active_only=False):
            self.delete_room_type(rt.id)
        self._run("DELETE FROM properties WHERE id=?", (property_id,))

    # ------------------------------------------------------------------ room types and rates

    def save_room_type(self, rt: RoomType) -> RoomType:
        self._run("INSERT INTO room_types(id, property_id, data) VALUES(?, ?, ?) "
                  "ON CONFLICT(id) DO UPDATE SET property_id=excluded.property_id, data=excluded.data",
                  (rt.id, rt.property_id, json.dumps(rt.__dict__, ensure_ascii=False)))
        return rt

    def get_room_type(self, room_type_id: str) -> RoomType | None:
        row = self._one("SELECT data FROM room_types WHERE id=?", (room_type_id,))
        return RoomType(**json.loads(row["data"])) if row else None

    def list_room_types(self, property_id: str, active_only: bool = True) -> list[RoomType]:
        rows = self._all("SELECT data FROM room_types WHERE property_id=? ORDER BY rowid", (property_id,))
        types = sorted((RoomType(**json.loads(r["data"])) for r in rows), key=lambda t: (t.priority is None, t.priority or 0))  # ties: order added; unset priority last
        return [t for t in types if t.active or not active_only]

    def delete_room_type(self, room_type_id: str) -> None:
        self._run("DELETE FROM rate_rules WHERE room_type_id=?", (room_type_id,))
        self._run("DELETE FROM room_types WHERE id=?", (room_type_id,))

    def save_rate_rule(self, r: RateRule) -> RateRule:
        self._run('INSERT INTO rate_rules(id, room_type_id, start, "end", rate, label) VALUES(?,?,?,?,?,?) '
                  'ON CONFLICT(id) DO UPDATE SET start=excluded.start, "end"=excluded."end", rate=excluded.rate, '
                  "label=excluded.label",
                  (r.id, r.room_type_id, r.start.isoformat(), r.end.isoformat(), r.rate, r.label))
        return r

    def list_rate_rules(self, room_type_id: str) -> list[RateRule]:
        return [RateRule(room_type_id=r["room_type_id"], start=date.fromisoformat(r["start"]),
                         end=date.fromisoformat(r["end"]), rate=r["rate"], label=r["label"], id=r["id"])
                for r in self._all("SELECT * FROM rate_rules WHERE room_type_id=? ORDER BY start", (room_type_id,))]

    def delete_rate_rule(self, rule_id: str) -> None:
        self._run("DELETE FROM rate_rules WHERE id=?", (rule_id,))

    # ------------------------------------------------------------------ bookings

    def blocking_bookings(self, room_type_id: str, check_in: date, check_out: date) -> list[Booking]:
        marks = ",".join("?" for _ in BLOCKING)
        rows = self._all(f"SELECT * FROM bookings WHERE room_type_id=? AND status IN ({marks}) "
                         "AND check_in < ? AND check_out > ?",
                         (room_type_id, *BLOCKING, check_out.isoformat(), check_in.isoformat()))
        return [_booking(r) for r in rows]

    def free_rooms(self, rt: RoomType, check_in: date, check_out: date, now: datetime, ignore_phone: str = "") -> int:
        """ignore_phone: that guest's own unpaid holds count as free (their new enquiry replaces them, 2026-11-22)."""
        live = [b for b in self.blocking_bookings(rt.id, check_in, check_out)
                if not (ignore_phone and b.status == "hold" and b.guest_phone == ignore_phone)]
        return free_units(rt, live, check_in, check_out, now)

    def create_hold(self, b: Booking, now: datetime, replace_own: bool = False) -> Booking:
        """Insert the booking as a hold if enough rooms are free; raise SoldOut otherwise. replace_own: the guest's
        own older unpaid holds do not count (the bot closes them right after, one open enquiry per guest)."""
        rt = self.get_room_type(b.room_type_id)
        if rt is None:
            raise SoldOut("unknown room type")
        with self._tx() as db:
            marks = ",".join("?" for _ in BLOCKING)
            rows = db.execute(f"SELECT * FROM bookings WHERE room_type_id=? AND status IN ({marks}) "
                              "AND check_in < ? AND check_out > ?",
                              (b.room_type_id, *BLOCKING, b.check_out.isoformat(), b.check_in.isoformat())).fetchall()
            live = [x for x in (_booking(r) for r in rows)
                    if not (replace_own and x.status == "hold" and x.guest_phone == b.guest_phone)]
            if free_units(rt, live, b.check_in, b.check_out, now) < b.rooms:
                raise SoldOut(f"only fewer than {b.rooms} room(s) free")
            if b.status == "paid" and not b.room_numbers and rt.room_list:  # a desk booking paid on the spot
                b.room_numbers = ", ".join(allocate_rooms(rt, b, live, now))
            self._insert_booking(db, b)
        return b

    def reinstate_hold(self, b: Booking, now: datetime, hold_until: datetime) -> None:
        """An unpaid booking whose hold ran out gets its rooms back: the SAME booking (id, stay, rooms, advance) becomes a
        hold again until `hold_until`. SoldOut when fewer of its rooms are free now; the booking itself is not counted."""
        rt = self.get_room_type(b.room_type_id)
        if rt is None:
            raise SoldOut("unknown room type")
        with self._tx() as db:
            marks = ",".join("?" for _ in BLOCKING)
            rows = db.execute(f"SELECT * FROM bookings WHERE room_type_id=? AND status IN ({marks}) "
                              "AND check_in < ? AND check_out > ? AND id != ?",
                              (b.room_type_id, *BLOCKING, b.check_out.isoformat(), b.check_in.isoformat(), b.id)).fetchall()
            live = [_booking(r) for r in rows]
            if free_units(rt, live, b.check_in, b.check_out, now) < b.rooms:
                raise SoldOut(f"only fewer than {b.rooms} room(s) free")
            db.execute("UPDATE bookings SET status='hold', hold_expires_at=? WHERE id=? AND status IN ('hold','expired')",
                       (_iso(hold_until), b.id))

    def clear_bookings(self) -> dict[str, int]:
        """Every booking with its payments, charges, refunds and ID proofs (owner, 2026-11-19). Chats, guests, rooms,
        photos and settings stay."""
        counts = {}
        with self._tx() as db:
            for table in ("bookings", "charges", "refunds", "id_proofs"):
                counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                db.execute(f"DELETE FROM {table}")
        return counts

    def clear_package_bookings(self) -> dict[str, int]:
        """Every package booking (Kanthalloor, paid or not) and the companion record of every chat that points at one. Chats,
        guests, properties and settings stay. Owner's delete-all, 2026-12-09."""
        counts = {}
        with self._tx() as db:
            counts["package_bookings"] = db.execute("SELECT COUNT(*) FROM package_bookings").fetchone()[0]
            db.execute("DELETE FROM package_bookings")
            rows = db.execute("SELECT phone, data FROM chat_state").fetchall()
            cleared = 0
            for row in rows:
                state = json.loads(row["data"])
                if state.pop("agent_companion", None) is not None:
                    cleared += 1
                    db.execute("UPDATE chat_state SET data=? WHERE phone=?", (json.dumps(state, ensure_ascii=False), row["phone"]))
            counts["companion_records"] = cleared
        return counts

    def clear_bookings_and_chats(self) -> dict[str, int]:
        """Before a client starts testing: every booking (with its payments, charges, refunds and ID proofs), every
        chat and the bot's memory of each chat. Properties, rooms, photos, guests and users stay."""
        counts = {}
        with self._tx() as db:
            for table in ("bookings", "charges", "refunds", "id_proofs", "chat", "chat_state"):
                counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                db.execute(f"DELETE FROM {table}")
        return counts

    def delete_phone_data(self, phone: str) -> dict[str, int]:
        """Tester 'reset all': this one phone's UNPAID bookings (with their charges, refunds and ID proofs, so the rooms
        are free again), its chat, its chat state and, when no paid booking is left, its guest record. Paid / checked-in
        / checked-out bookings are always kept (2026-11-27). Nothing of any other phone is touched."""
        counts = {}
        keep = ("paid", "checked_in", "checked_out")
        with self._tx() as db:
            ids = [r[0] for r in db.execute(
                f"SELECT id FROM bookings WHERE guest_phone = ? AND status NOT IN ({','.join('?' * len(keep))})",
                (phone, *keep)).fetchall()]
            marks = ",".join("?" * len(ids))
            for table in ("charges", "refunds", "id_proofs"):
                counts[table] = db.execute(f"DELETE FROM {table} WHERE booking_id IN ({marks})", ids).rowcount                     if ids else 0
            counts["bookings"] = db.execute(f"DELETE FROM bookings WHERE id IN ({marks})", ids).rowcount if ids else 0
            paid_left = db.execute("SELECT COUNT(*) FROM bookings WHERE guest_phone = ?", (phone,)).fetchone()[0]
            for table in ("chat", "chat_state", "photo_sends") + (() if paid_left else ("guests",)):
                counts[table] = db.execute(f"DELETE FROM {table} WHERE phone = ?", (phone,)).rowcount
        return counts

    # ------------------------------------------------------------------ package bookings (Kanthalloor, per person)

    def get_package_booking(self, booking_id: str) -> dict[str, Any] | None:
        rows = self._all("SELECT data FROM package_bookings WHERE id=?", (booking_id,))
        return json.loads(rows[0]["data"]) if rows else None

    def list_package_bookings(self, property_id: str) -> list[dict[str, Any]]:
        return [json.loads(r["data"]) for r in self._all(
            "SELECT data FROM package_bookings WHERE property_id=? ORDER BY check_in DESC, id", (property_id,))]

    def _put_package(self, db: sqlite3.Connection, pb: dict[str, Any]) -> None:
        # An upsert on the id only: a conflicting write on another booking raises instead of replacing it.
        db.execute("INSERT INTO package_bookings (id, property_id, phone, stay_id, status, check_in, check_out, companion_of, "
                   "data) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET property_id=excluded.property_id, "
                   "phone=excluded.phone, stay_id=excluded.stay_id, status=excluded.status, check_in=excluded.check_in, "
                   "check_out=excluded.check_out, companion_of=excluded.companion_of, data=excluded.data",
                   (pb["id"], pb["property_id"], pb.get("phone", ""), pb["stay_id"], pb["status"], pb["check_in"],
                    pb["check_out"], pb.get("companion_of") or "", json.dumps(pb, ensure_ascii=False)))

    def find_open_package(self, property_id: str, phone: str, stay_id: str, check_in: str, check_out: str,
                          companion_of: str | None = None) -> dict[str, Any] | None:
        """The guest's newest package booking for these exact dates that is not cancelled (so it is renewed, not doubled).
        A companion's booking (companion_of = the paid booking id) is looked up apart from the guest's own bookings."""
        rows = self._all("SELECT data FROM package_bookings WHERE property_id=? AND phone=? AND stay_id=? AND check_in=? "
                         "AND check_out=? AND status != 'cancelled' AND companion_of=? ORDER BY rowid DESC LIMIT 1",
                         (property_id, phone, stay_id, check_in, check_out, companion_of or ""))
        return json.loads(rows[0]["data"]) if rows else None

    def _held_leases(self) -> list[Lease]:
        if not hasattr(self._tls, "held"):
            self._tls.held = []
        return self._tls.held

    def guard(self) -> None:
        """Before any package mutation or payment call: every lease this thread holds must still be ours. A lost lease
        raises LeaseLost, so nothing is written and no link is made or closed."""
        for held in self._held_leases():
            held.check()

    @contextmanager
    def lease(self, key: str, *, wait_s: float = 0.0, ttl_s: int = LEASE_TTL,
              heartbeat_s: float | None = None) -> Iterator[Lease]:
        """A cross-process lock kept in the database, with a heartbeat: while the block runs, a background thread extends
        the lease every `heartbeat_s` (default: a third of ttl_s). Waits up to `wait_s` seconds, then raises LeaseBusy. If
        the heartbeat cannot extend it (another owner took it, or the database failed), the lease is marked lost and every
        later guard() raises LeaseLost."""
        token, deadline = secrets.token_hex(8), time.monotonic() + wait_s
        while not self._take_lease(key, token, ttl_s):
            if time.monotonic() >= deadline:
                raise LeaseBusy(key)
            time.sleep(0.05)
        held = Lease(self, key, token, ttl_s)
        stop = threading.Event()
        interval = heartbeat_s if heartbeat_s is not None else ttl_s / 3

        def beat_loop() -> None:
            while not stop.wait(interval):
                try:
                    if not held.beat():
                        return
                except Exception:  # a database error: the lease may lapse, so the holder must stop
                    log.exception("Lease heartbeat failed for %s", key)
                    held.lost = True
                    return

        beater = threading.Thread(target=beat_loop, name=f"lease-{key}", daemon=True)
        beater.start()
        self._held_leases().append(held)
        try:
            yield held
        finally:
            self._held_leases().remove(held)
            stop.set()
            beater.join(timeout=5)
            held.release()

    def _take_lease(self, key: str, token: str, ttl_s: int) -> bool:
        now = _now()
        with self._tx() as db:
            row = db.execute("SELECT expires_at FROM package_leases WHERE key=?", (key,)).fetchone()
            if row is not None and row["expires_at"] > now.isoformat():
                return False
            db.execute("INSERT INTO package_leases (key, token, expires_at) VALUES (?,?,?) "
                       "ON CONFLICT(key) DO UPDATE SET token=excluded.token, expires_at=excluded.expires_at",
                       (key, token, (now + timedelta(seconds=ttl_s)).isoformat()))
            return True

    def add_package_alert(self, property_id: str, booking_id: str, status: str, detail: str, text: str,
                          at: datetime) -> None:
        with self._tx() as db:
            db.execute("INSERT INTO package_alerts (property_id, booking_id, status, detail, text, at) VALUES (?,?,?,?,?,?)",
                       (property_id, booking_id, status, detail[:300], text[:1000], at.isoformat()))

    def list_package_alerts(self, property_id: str, limit: int = 30) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM package_alerts WHERE property_id=? ORDER BY id DESC LIMIT ?",
                                           (property_id, limit))]

    def save_package_booking(self, pb: dict[str, Any]) -> None:
        self.guard()
        with self._tx() as db:
            self._put_package(db, pb)

    def reserve_package(self, pb: dict[str, Any], now: datetime, stock: int, lo: int, hi: int, stay_name: str) -> None:
        """Hold units of one stay for a package booking. One transaction (BEGIN IMMEDIATE): two guests can never get the
        same unit. A unit is busy when a paid booking or a live hold of the same stay overlaps the stay on any night.
        Sets pb['units'] and pb['occupancy']. SoldOut when the group does not fit the free units."""
        from app.resort import packages
        self.guard()
        with self._tx() as db:
            rows = db.execute("SELECT data, status FROM package_bookings WHERE property_id=? AND stay_id=? "
                              "AND check_in < ? AND check_out > ? AND id != ?",
                              (pb["property_id"], pb["stay_id"], pb["check_out"], pb["check_in"], pb["id"])).fetchall()
            taken: set[str] = set()
            for r in rows:
                other = json.loads(r["data"])
                live = r["status"] == "paid" or (r["status"] == "hold" and _dt(other.get("hold_expires_at")) is not None
                                                 and _dt(other["hold_expires_at"]) > now)
                if live:
                    taken.update(other.get("units") or [])
            free = [label for label in (f"{stay_name} {i}" for i in range(1, stock + 1)) if label not in taken]
            try:
                occupancy = packages.allocate(pb["adults"], len(free), lo, hi)
            except packages.PackageError as exc:
                raise SoldOut(str(exc)) from None
            pb["units"], pb["occupancy"] = free[:len(occupancy)], occupancy
            try:
                self._put_package(db, pb)
            except pgdb.integrity_errors() as exc:  # the unique index: an open booking for these dates already exists
                raise DuplicatePackageBooking(str(exc)) from None

    def package_holds_due(self, now: datetime) -> list[str]:
        """Ids of package holds whose time has run out (checked again under each booking's lease before expiring)."""
        due = []
        for r in self._all("SELECT data FROM package_bookings WHERE status='hold'"):
            pb = json.loads(r["data"])
            if _dt(pb.get("hold_expires_at")) is not None and _dt(pb["hold_expires_at"]) <= now:
                due.append(pb["id"])
        return due

    def expire_package_hold(self, booking_id: str, now: datetime) -> dict[str, Any] | None:
        """Status 'expired' (units free again, the booking kept) only if it is still a hold whose time ran out."""
        self.guard()
        with self._tx() as db:
            row = db.execute("SELECT data FROM package_bookings WHERE id=? AND status='hold'", (booking_id,)).fetchone()
            if row is None:
                return None
            pb = json.loads(row["data"])
            if _dt(pb.get("hold_expires_at")) is None or _dt(pb["hold_expires_at"]) > now:
                return None
            pb["status"], pb["updated_at"] = "expired", now.isoformat()
            self._put_package(db, pb)
            return pb

    def create_holds(self, parts: list[Booking], now: datetime, replace_own: bool = False) -> list[Booking]:
        """One stay over several room types (1 Basic + 1 Standard): all parts are held together or none (SoldOut).
        Every part gets group_id = the first part's id."""
        with self._tx() as db:
            for b in parts:
                rt = self.get_room_type(b.room_type_id)
                if rt is None:
                    raise SoldOut("unknown room type")
                marks = ",".join("?" for _ in BLOCKING)
                rows = db.execute(f"SELECT * FROM bookings WHERE room_type_id=? AND status IN ({marks}) "
                                  "AND check_in < ? AND check_out > ?",
                                  (b.room_type_id, *BLOCKING, b.check_out.isoformat(), b.check_in.isoformat())).fetchall()
                live = [x for x in (_booking(r) for r in rows)
                        if not (replace_own and x.status == "hold" and x.guest_phone == b.guest_phone)]
                if free_units(rt, live, b.check_in, b.check_out, now) < b.rooms:
                    raise SoldOut(f"only fewer than {b.rooms} {rt.name} room(s) free")
            for b in parts:
                self._insert_booking(db, b)
            gid = parts[0].id
            for b in parts:
                b.group_id = gid
                db.execute("UPDATE bookings SET group_id=? WHERE id=?", (gid, b.id))
        return parts

    def list_group(self, b: Booking) -> list[Booking]:
        """All parts of b's stay (just [b] for an ordinary booking), first part first."""
        if not b.group_id:
            return [b]
        rows = self._all("SELECT * FROM bookings WHERE group_id=? ORDER BY rowid", (b.group_id,))
        return [_booking(r) for r in rows] or [b]

    def add_manual_booking(self, b: Booking, now: datetime) -> Booking:
        """Dashboard walk-in / phone booking: same room check as the bot."""
        return self.create_hold(b, now)

    def _insert_booking(self, db: sqlite3.Connection, b: Booking) -> None:
        # ids are short (RB- + 6 hex): with thousands of bookings two can clash, so a taken id is drawn again
        while db.execute("SELECT 1 FROM bookings WHERE id=?", (b.id,)).fetchone():
            b.id = new_id("RB")
        db.execute(
            "INSERT INTO bookings(id, property_id, room_type_id, guest_phone, guest_name, language, check_in, "
            "check_out, adults, children, rooms, total, advance, status, created_at, hold_expires_at, paid_at, "
            "payment_link_id, payment_link_url, razorpay_payment_id, notes, payment_method, payment_ref, amount_paid, "
            "payment_note, received_by, checked_in_at, checked_out_at, room_numbers, cancel_reason, group_id, advance_pct, "
            "terms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (b.id, b.property_id, b.room_type_id, b.guest_phone, b.guest_name, b.language, b.check_in.isoformat(),
             b.check_out.isoformat(), b.adults, b.children, b.rooms, b.total, b.advance, b.status,
             _iso(b.created_at), _iso(b.hold_expires_at), _iso(b.paid_at), b.payment_link_id, b.payment_link_url,
             b.razorpay_payment_id, b.notes, b.payment_method, b.payment_ref, b.amount_paid, b.payment_note,
             b.received_by, _iso(b.checked_in_at), _iso(b.checked_out_at), b.room_numbers, b.cancel_reason, b.group_id,
             b.advance_pct, json.dumps(b.terms or _terms_of_property(db, b.property_id))))

    def save_booking(self, b: Booking) -> Booking:
        """Update an existing booking (status, payment ids, notes...). A paid booking with no rooms yet gets the
        highest-priority free rooms of its room type (RoomType.room_list), so every way of paying allocates."""
        if b.status == "paid" and not b.room_numbers:
            self.assign_rooms(b)
        self._run(
            "UPDATE bookings SET guest_name=?, language=?, status=?, hold_expires_at=?, paid_at=?, "
            "payment_link_id=?, payment_link_url=?, razorpay_payment_id=?, notes=?, total=?, advance=?, payment_method=?, "
            "payment_ref=?, amount_paid=?, payment_note=?, received_by=?, checked_in_at=?, checked_out_at=?, "
            "room_numbers=?, cancel_reason=? WHERE id=?",
            (b.guest_name, b.language, b.status, _iso(b.hold_expires_at), _iso(b.paid_at), b.payment_link_id,
             b.payment_link_url, b.razorpay_payment_id, b.notes, b.total, b.advance, b.payment_method, b.payment_ref,
             b.amount_paid, b.payment_note, b.received_by, _iso(b.checked_in_at), _iso(b.checked_out_at),
            b.room_numbers, b.cancel_reason, b.id))
        return b

    def assign_rooms(self, b: Booking, now: datetime | None = None) -> list[str]:
        """Fill b.room_numbers (not saved here) from the room type's priority list. Empty if no list is set."""
        rt = self.get_room_type(b.room_type_id)
        if rt is None or not rt.room_list:
            return []
        rooms = allocate_rooms(rt, b, self.blocking_bookings(rt.id, b.check_in, b.check_out),
                               now or datetime.now(timezone.utc))
        b.room_numbers = ", ".join(rooms)
        return rooms

    def get_booking(self, booking_id: str) -> Booking | None:
        row = self._one("SELECT * FROM bookings WHERE id=?", (booking_id,))
        return _booking(row) if row else None

    def find_booking_by_link(self, payment_link_id: str) -> Booking | None:
        row = self._one("SELECT * FROM bookings WHERE payment_link_id=? AND payment_link_id<>''", (payment_link_id,))
        return _booking(row) if row else None

    def list_bookings(self, *, property_id: str | None = None, status: str | None = None,
                      phone: str | None = None, start: date | None = None, end: date | None = None,
                      limit: int = 500) -> list[Booking]:
        """Newest first. start/end keep bookings whose stay overlaps [start, end)."""
        where, args = ["1=1"], []
        for col, val in (("property_id", property_id), ("status", status), ("guest_phone", phone)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        if start:
            where.append("check_out > ?")
            args.append(start.isoformat())
        if end:
            where.append("check_in < ?")
            args.append(end.isoformat())
        rows = self._all(f"SELECT * FROM bookings WHERE {' AND '.join(where)} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                         (*args, limit))
        return [_booking(r) for r in rows]

    def expire_holds(self, now: datetime) -> list[Booking]:
        """Mark unpaid holds past their time as expired; returns them so the bot can tell the guest."""
        rows = self._all("SELECT * FROM bookings WHERE status='hold' AND hold_expires_at IS NOT NULL "
                         "AND hold_expires_at <= ?", (_iso(now),))
        expired = [_booking(r) for r in rows]
        for b in expired:
            self._run("UPDATE bookings SET status='expired' WHERE id=? AND status='hold'", (b.id,))
            b.status = "expired"
        return expired

    # ------------------------------------------------------------------ guests

    def upsert_guest(self, g: Guest) -> Guest:
        self._run("INSERT INTO guests(phone, name, language, offers_consent, first_seen, last_seen, notes) "
                  "VALUES(?,?,?,?,?,?,?) ON CONFLICT(phone) DO UPDATE SET name=excluded.name, "
                  "language=excluded.language, offers_consent=excluded.offers_consent, "
                  "last_seen=excluded.last_seen, notes=excluded.notes",
                  (g.phone, g.name, g.language, int(g.offers_consent), _iso(g.first_seen), _iso(g.last_seen), g.notes))
        return g

    @staticmethod
    def _guest(r: sqlite3.Row) -> Guest:
        return Guest(r["phone"], r["name"], r["language"], bool(r["offers_consent"]), _dt(r["first_seen"]),
                     _dt(r["last_seen"]), r["notes"])

    def get_guest(self, phone: str) -> Guest | None:
        row = self._one("SELECT * FROM guests WHERE phone=?", (phone,))
        return self._guest(row) if row else None

    def touch_guest(self, phone: str, now: datetime, *, name: str = "", language: str | None = None) -> Guest:
        g = self.get_guest(phone) or Guest(phone, first_seen=now)
        g.last_seen = now
        if name and not g.name:
            g.name = name
        if language:
            g.language = language
        return self.upsert_guest(g)

    def list_guests(self, limit: int = 500) -> list[Guest]:
        return [self._guest(r) for r in self._all("SELECT * FROM guests ORDER BY last_seen DESC NULLS LAST LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ chat

    def add_chat(self, m: ChatMessage) -> int:
        """Store a message and return its id (a later message always has a bigger one)."""
        with self._lock:
            cur = self._db.execute("INSERT INTO chat(phone, direction, text, at, source, wamid) VALUES(?,?,?,?,?,?) "
                                   "RETURNING id", (m.phone, m.direction, m.text, _iso(m.at), m.source, m.wamid or ""))
            return int(cur.fetchone()[0])

    def save_photo_send(self, wamid: str, phone: str, kind: str, ref: str, property_id: str, room_type_id: str,
                        room_number: str, at: datetime) -> None:
        """A photo or room label we sent: its WhatsApp id -> the photo id (ref) and its room, as it was AT SENDING
        (room_type_id 'resort' = a general resort photo). A swipe-reply to it finds the room even if the dashboard
        changes later."""
        if not wamid:
            return
        self._run("INSERT INTO photo_sends(wamid, phone, kind, ref, property_id, room_type_id, room_number, at) "
                  "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(wamid) DO UPDATE SET phone=excluded.phone, kind=excluded.kind, "
                  "ref=excluded.ref, property_id=excluded.property_id, room_type_id=excluded.room_type_id, "
                  "room_number=excluded.room_number, at=excluded.at", (wamid, phone, kind, ref, property_id, room_type_id, room_number, _iso(at)))

    def photo_infos(self) -> dict[str, dict[str, Any]]:
        """Every photo's info: ref (the stable photo id) -> {name: the uploaded file's name, sha: checksum of the file
        bytes, common: a resort photo (courtyard, beach ...) rather than a room's, caption: the owner's caption}."""
        return {r["ref"]: {"name": r["name"], "sha": r["sha"], "common": bool(r["common"]), "caption": r["caption"]}
                for r in self._all("SELECT * FROM photo_info")}

    def save_photo_info(self, ref: str, *, name: str | None = None, sha: str | None = None,
                        common: bool | None = None, caption: str | None = None) -> None:
        """Only the fields given change."""
        with self._lock:
            self._db.execute("INSERT INTO photo_info(ref) VALUES(?) ON CONFLICT(ref) DO NOTHING", (ref,))
            for col, value in (("name", name), ("sha", sha), ("caption", caption),
                               ("common", None if common is None else int(common))):
                if value is not None:
                    self._db.execute(f"UPDATE photo_info SET {col}=? WHERE ref=?", (value, ref))

    def photo_send(self, phone: str, wamid: str) -> dict[str, str] | None:
        """The photo / label this guest's swipe-reply points at, or None."""
        if not wamid:
            return None
        r = self._one("SELECT * FROM photo_sends WHERE phone=? AND wamid=?", (phone, wamid))
        return dict(r) if r else None

    def chat_by_wamid(self, phone: str, wamid: str) -> ChatMessage | None:
        """The stored message with this WhatsApp id (the one a guest swipe-replied to), or None."""
        if not wamid:
            return None
        r = self._one("SELECT * FROM chat WHERE phone=? AND wamid=? ORDER BY id DESC LIMIT 1", (phone, wamid))
        return ChatMessage(r["phone"], r["direction"], r["text"], _dt(r["at"]), r["source"], r["wamid"]) if r else None  # type: ignore[arg-type]

    def last_outbound_text(self, phone: str) -> str | None:
        """The newest message we sent this guest (None if we never wrote to them)."""
        row = self._one("SELECT text FROM chat WHERE phone=? AND direction='out' ORDER BY id DESC LIMIT 1", (phone,))
        return row["text"] if row else None

    def last_chat_id(self, phone: str, direction: str) -> int:
        row = self._one("SELECT MAX(id) AS i FROM chat WHERE phone=? AND direction=?", (phone, direction))
        return int(row["i"] or 0) if row else 0

    def list_chat(self, phone: str, limit: int = 100) -> list[ChatMessage]:
        rows = self._all("SELECT * FROM (SELECT * FROM chat WHERE phone=? ORDER BY id DESC LIMIT ?) AS recent ORDER BY id",
                         (phone, limit))
        return [ChatMessage(r["phone"], r["direction"], r["text"], _dt(r["at"]), r["source"], r["wamid"]) for r in rows]  # type: ignore[arg-type]

    def list_conversations(self, limit: int = 200) -> list[dict[str, Any]]:
        """One row per guest: last message, newest first (for the dashboard inbox)."""
        rows = self._all(
            "SELECT c.phone, c.text, c.at, c.direction, COALESCE(s.paused, 0) AS paused, g.name AS name "
            "FROM chat c JOIN (SELECT phone, MAX(id) AS mid FROM chat GROUP BY phone) m ON c.id = m.mid "
            "LEFT JOIN chat_state s ON s.phone = c.phone LEFT JOIN guests g ON g.phone = c.phone "
            "ORDER BY c.id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def list_states(self) -> list[tuple[str, dict[str, Any]]]:
        """Every guest's chat state as (phone, data) (the big-group watch looks for open enquiries)."""
        return [(r["phone"], json.loads(r["data"])) for r in self._all("SELECT phone, data FROM chat_state")]

    def get_state(self, phone: str) -> dict[str, Any]:
        row = self._one("SELECT data FROM chat_state WHERE phone=?", (phone,))
        return json.loads(row["data"]) if row else {}

    def set_state(self, phone: str, data: dict[str, Any]) -> None:
        self._run("INSERT INTO chat_state(phone, data) VALUES(?, ?) ON CONFLICT(phone) DO UPDATE SET data=excluded.data",
                  (phone, json.dumps(data, ensure_ascii=False)))

    def set_paused(self, phone: str, paused: bool, now: datetime | None = None) -> None:
        self._run("INSERT INTO chat_state(phone, data, paused, paused_at) VALUES(?, '{}', ?, ?) "
                  "ON CONFLICT(phone) DO UPDATE SET paused=excluded.paused, paused_at=excluded.paused_at",
                  (phone, int(paused), _iso(now) if paused else None))

    def is_paused(self, phone: str) -> tuple[bool, datetime | None]:
        row = self._one("SELECT paused, paused_at FROM chat_state WHERE phone=?", (phone,))
        return (bool(row["paused"]), _dt(row["paused_at"])) if row else (False, None)

    def mark_event_processed(self, event_id: str, now: datetime) -> bool:
        """True the first time an id is seen (webhook dedupe)."""
        with self._lock:
            cur = self._db.execute("INSERT INTO events(id, at) VALUES(?, ?) ON CONFLICT(id) DO NOTHING",
                                   (event_id, _iso(now)))
            return cur.rowcount == 1

    # ------------------------------------------------------------------ dashboard users

    def save_user(self, u: DashboardUser) -> None:
        self._run("INSERT INTO users(email, data) VALUES(?, ?) ON CONFLICT(email) DO UPDATE SET data=excluded.data",
                  (u.email.lower(), json.dumps(u.__dict__, ensure_ascii=False)))

    def get_user(self, email: str) -> DashboardUser | None:
        row = self._one("SELECT data FROM users WHERE email=?", (email.lower(),))
        return DashboardUser(**json.loads(row["data"])) if row else None

    def list_users(self) -> list[DashboardUser]:
        return [DashboardUser(**json.loads(r["data"])) for r in self._all("SELECT data FROM users ORDER BY email")]

    def delete_user(self, email: str) -> None:
        self._run("DELETE FROM users WHERE email=?", (email.lower(),))

    # ------------------------------------------------------------------ folio, refunds, ID proofs

    def add_charge(self, c: Charge) -> Charge:
        while self._one("SELECT 1 FROM charges WHERE id=?", (c.id,)):  # short ids: draw again on a clash
            c.id = new_id("CH")
        self._run("INSERT INTO charges(id, booking_id, description, amount, at, category, added_by) VALUES(?,?,?,?,?,?,?)",
                  (c.id, c.booking_id, c.description, c.amount, _iso(c.at), c.category, c.added_by))
        return c

    def list_charges(self, booking_id: str) -> list[Charge]:
        return [Charge(r["booking_id"], r["description"], r["amount"], _dt(r["at"]), r["category"],  # type: ignore[arg-type]
                       r["added_by"], r["id"])
                for r in self._all("SELECT * FROM charges WHERE booking_id=? ORDER BY at", (booking_id,))]

    def charges_by_booking(self) -> dict[str, list[Charge]]:
        """Every charge, grouped by booking (one query, for reports over many bookings)."""
        out: dict[str, list[Charge]] = {}
        for r in self._all("SELECT * FROM charges ORDER BY at"):
            out.setdefault(r["booking_id"], []).append(Charge(r["booking_id"], r["description"], r["amount"],  # type: ignore[arg-type]
                                                               _dt(r["at"]), r["category"], r["added_by"], r["id"]))
        return out

    def refunds_by_booking(self) -> dict[str, list[Refund]]:
        out: dict[str, list[Refund]] = {}
        for r in self.list_refunds():
            out.setdefault(r.booking_id, []).append(r)
        return out

    def delete_charge(self, charge_id: str) -> None:
        self._run("DELETE FROM charges WHERE id=?", (charge_id,))

    def add_refund(self, r: Refund) -> Refund:
        while self._one("SELECT 1 FROM refunds WHERE id=?", (r.id,)):  # short ids: draw again on a clash
            r.id = new_id("RF")
        self._run('INSERT INTO refunds(id, booking_id, amount, at, method, ref, note, "by") VALUES(?,?,?,?,?,?,?,?)',
                  (r.id, r.booking_id, r.amount, _iso(r.at), r.method, r.ref, r.note, r.by))
        return r

    def list_refunds(self, booking_id: str | None = None) -> list[Refund]:
        rows = (self._all("SELECT * FROM refunds WHERE booking_id=? ORDER BY at", (booking_id,)) if booking_id
                else self._all("SELECT * FROM refunds ORDER BY at"))
        return [Refund(r["booking_id"], r["amount"], _dt(r["at"]), r["method"], r["ref"], r["note"],  # type: ignore[arg-type]
                       r["by"], r["id"]) for r in rows]

    def save_id_proof(self, p: IdProof) -> IdProof:
        self._run("INSERT INTO id_proofs(id, booking_id, guest_no, id_type, received_at, last4, mime, data, status, "
                  "verified_by, delete_after) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                  "id_type=excluded.id_type, last4=excluded.last4, mime=excluded.mime, data=excluded.data, "
                  "status=excluded.status, verified_by=excluded.verified_by, delete_after=excluded.delete_after",
                  (p.id, p.booking_id, p.guest_no, p.id_type, _iso(p.received_at), p.last4, p.mime, p.data, p.status,
                   p.verified_by, p.delete_after.isoformat() if p.delete_after else None))
        return p

    @staticmethod
    def _id_proof(r: sqlite3.Row, with_data: bool) -> IdProof:
        return IdProof(r["booking_id"], r["guest_no"], r["id_type"], _dt(r["received_at"]),  # type: ignore[arg-type]
                       r["last4"], r["mime"], (r["data"] or b"") if with_data else b"", r["status"], r["verified_by"],
                       date.fromisoformat(r["delete_after"]) if r["delete_after"] else None, r["id"])

    def list_id_proofs(self, booking_id: str, with_data: bool = False) -> list[IdProof]:
        return [self._id_proof(r, with_data)
                for r in self._all("SELECT * FROM id_proofs WHERE booking_id=? ORDER BY guest_no, received_at",
                                   (booking_id,))]

    def get_id_proof(self, proof_id: str) -> IdProof | None:
        row = self._one("SELECT * FROM id_proofs WHERE id=?", (proof_id,))
        return self._id_proof(row, True) if row else None

    def delete_expired_id_proofs(self, today: date) -> int:
        """Privacy clean-up: drop ID photos whose delete_after date has passed. Returns how many."""
        with self._lock:
            cur = self._db.execute("DELETE FROM id_proofs WHERE delete_after IS NOT NULL AND delete_after < ?",
                                   (today.isoformat(),))
            return cur.rowcount


# ------------------------------------------------------------------ which database

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_open_lock = threading.Lock()
_imported: dict[str, str] = {}  # database URL -> "postgres" (ready) or "sqlite" (the import failed: SQLite is used)


def sqlite_path() -> Path:
    """RESORT_DB_PATH (default data/resort.sqlite3). On Postgres it still names the folder of photos and logs."""
    return Path(os.environ.get("RESORT_DB_PATH") or PROJECT_ROOT / "data" / "resort.sqlite3")


def database_url() -> str:
    return os.environ.get("RESORT_DATABASE_URL", "").strip().strip("\"'")


def open_repo() -> ResortRepo:
    """The resort database: PostgreSQL when RESORT_DATABASE_URL is set, else the SQLite file at RESORT_DB_PATH.

    The first time Postgres is used, an existing SQLite file is copied into it (all or nothing, row counts checked).
    If that copy fails, the bot keeps running on the SQLite file, untouched, and the error is logged; the next start
    tries again. The SQLite file is never changed or deleted by the copy, so it stays as a backup."""
    path, url = sqlite_path(), database_url()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not url:
        return ResortRepo(path)
    with _open_lock:
        if url not in _imported:
            _imported[url] = _prepare_postgres(url, path)
    if _imported[url] == "sqlite":
        return ResortRepo(path)
    return ResortRepo(path, url=url)


def _prepare_postgres(url: str, path: Path) -> str:
    try:
        repo = ResortRepo(path, url=url)  # makes the tables
    except Exception:
        log.exception("RESORT DATABASE: cannot open PostgreSQL; using the SQLite file %s", path)
        return "sqlite"
    try:
        if path.exists():
            counts = pgdb.import_sqlite(repo._db, str(path))
            if counts is not None:
                log.warning("RESORT DATABASE: copied the SQLite file into PostgreSQL, rows per table: %s",
                            ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
                ResortRepo(path, url=url)._db.close()  # the copied rows go through the start-up checks once more
        log.warning("RESORT DATABASE: PostgreSQL")
        return "postgres"
    except Exception:
        log.exception("RESORT DATABASE: copying %s into PostgreSQL failed (nothing was saved there); "
                      "still using the SQLite file", path)
        return "sqlite"
    finally:
        repo._db.close()


def active_backend() -> str:
    """'postgres' or 'sqlite' (for /health)."""
    url = database_url()
    return _imported.get(url, "not opened yet") if url else "sqlite"

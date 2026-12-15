"""Run the resort tests on PostgreSQL too: set RESORT_TEST_PG_URL to an EMPTY test database (never the live one).

Each SQLite path a test opens becomes its own Postgres schema (the same path = the same schema, so a second ResortRepo
on that path is a second connection to the same data, as in SQLite). The schemas are dropped after each test.
Without RESORT_TEST_PG_URL nothing changes: the tests use SQLite files.
"""

from __future__ import annotations

import hashlib
import os

import pytest

from app.resort import db as dbmod

PG_URL = os.environ.get("RESORT_TEST_PG_URL", "").strip()


@pytest.fixture(autouse=True)
def _resort_on_postgres(monkeypatch: pytest.MonkeyPatch):
    if not PG_URL:
        yield
        return
    import psycopg

    original = dbmod.ResortRepo.__init__
    schemas: set[str] = set()
    opened: list[dbmod.ResortRepo] = []

    def init(self, path, *, url=None, schema=None):
        if url is None:
            schema = "t_" + hashlib.sha1(str(path).encode()).hexdigest()[:16]
            if schema not in schemas:
                with psycopg.connect(PG_URL, autocommit=True) as conn:
                    conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                    conn.execute(f"CREATE SCHEMA {schema}")
                schemas.add(schema)
            url = PG_URL
        opened.append(self)
        original(self, path, url=url, schema=schema)

    init.__wrapped__ = original  # type: ignore[attr-defined]
    monkeypatch.setattr(dbmod.ResortRepo, "__init__", init)
    yield
    for repo in opened:
        try:
            repo._db.close()
        except Exception:
            pass
    with psycopg.connect(PG_URL, autocommit=True) as conn:
        for schema in schemas:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

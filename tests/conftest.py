"""Shared test fixtures.

Three tiers, so the default `pytest` run is fast, free and safe:

  * unmarked  — pure logic. No network, no database. Always runs.
  * `db`      — talks to the real Supabase. Runs when SUPABASE_* is configured; every write
                goes through a `_TEST_` prefixed key that the fixture deletes afterwards.
  * `llm`     — spends real Gemini free-tier quota (~20 requests/DAY, and one question costs
                2-5). Skipped unless RUN_LLM=1, so it can never be burned by accident.
  * `net`     — third-party sources (yfinance / Screener / Google News). Skipped when
                NO_NET=1, so the suite still passes on a plane.

`fake_supabase` is an in-memory stand-in for the supabase-py builder chain, which is what lets
the DB-facing code (db/client.py, orchestrator/tools.py) be tested with no database at all.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

# The tests assert on auth behaviour, which now refuses to boot without a real secret (C1).
# A per-run value keeps the suite independent of whatever the developer has in .env.
os.environ.setdefault("AUTH_SECRET", "test-secret-not-the-insecure-default-0123456789")

TEST_EMAIL = "_TEST_qa_harness@example.invalid"


def pytest_collection_modifyitems(config, items):
    """Skip the marked tiers unless their preconditions hold."""
    no_db = not (os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY"))
    no_llm = os.environ.get("RUN_LLM") != "1"
    no_net = os.environ.get("NO_NET") == "1"
    for item in items:
        if "db" in item.keywords and no_db:
            item.add_marker(pytest.mark.skip(reason="SUPABASE_URL/SERVICE_KEY not set"))
        if "llm" in item.keywords and no_llm:
            item.add_marker(pytest.mark.skip(reason="set RUN_LLM=1 to spend Gemini quota"))
        if "net" in item.keywords and no_net:
            item.add_marker(pytest.mark.skip(reason="NO_NET=1"))


# --------------------------------------------------------------------------- fake supabase
class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    """Mimics supabase-py's fluent query builder over a list of dict rows."""

    def __init__(self, rows: list[dict], table: "_Table"):
        self._rows = rows
        self._table = table
        self._count = False
        self._limit = None
        self._range = None
        self._negate = False

    # -- filters
    def select(self, *_cols, count=None):
        self._count = count == "exact"
        return self

    def eq(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def neq(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) != val]
        return self

    def in_(self, col, vals):
        self._rows = [r for r in self._rows if r.get(col) in vals]
        return self

    def lte(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) <= val]
        return self

    def gte(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) >= val]
        return self

    def ilike(self, col, val):
        needle = str(val).lower()
        self._rows = [r for r in self._rows if str(r.get(col) or "").lower() == needle]
        return self

    def is_(self, col, val):
        want_null = val == "null" or val is None
        keep = (lambda r: r.get(col) is None) if want_null else (lambda r: r.get(col) == val)
        if self._negate:
            self._rows = [r for r in self._rows if not keep(r)]
            self._negate = False
        else:
            self._rows = [r for r in self._rows if keep(r)]
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    # -- shaping
    def order(self, col, desc=False):
        self._rows = sorted(self._rows, key=lambda r: (r.get(col) is None, r.get(col)),
                            reverse=desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def execute(self):
        total = len(self._rows)
        rows = self._rows
        if self._range is not None:
            start, end = self._range
            rows = rows[start:end + 1]
        elif self._limit is not None:
            rows = rows[: self._limit]
        else:
            rows = rows[: _Table.MAX_ROWS]   # PostgREST's 1000-row cap — the whole point of M4
        return _Result([dict(r) for r in rows], total if self._count else None)


class _Table:
    MAX_ROWS = 1000   # what Supabase actually enforces; see BUGS.md M4

    def __init__(self, store: dict, name: str):
        self._store = store
        self._name = name
        self._store.setdefault(name, [])

    @property
    def rows(self) -> list[dict]:
        return self._store[self._name]

    def select(self, *cols, count=None):
        return _Query(list(self.rows), self).select(*cols, count=count)

    def insert(self, row):
        rows = row if isinstance(row, list) else [row]
        out = []
        for r in rows:
            r = dict(r)
            r.setdefault("id", len(self.rows) + 1)
            self.rows.append(r)
            out.append(r)
        return _Immediate(out)

    def upsert(self, row, on_conflict=None, ignore_duplicates=False):
        rows = row if isinstance(row, list) else [row]
        keys = [k.strip() for k in (on_conflict or "").split(",") if k.strip()]
        out = []
        for r in rows:
            r = dict(r)
            existing = None
            if keys:
                existing = next(
                    (e for e in self.rows if all(e.get(k) == r.get(k) for k in keys)), None)
            if existing is not None:
                if not ignore_duplicates:
                    existing.update(r)
                out.append(existing)
            else:
                r.setdefault("id", len(self.rows) + 1)
                self.rows.append(r)
                out.append(r)
        return _Immediate(out)

    def update(self, patch):
        return _Mutation(self, "update", patch)

    def delete(self):
        return _Mutation(self, "delete", None)


class _Immediate:
    def __init__(self, data):
        self._data = data

    def execute(self):
        return _Result(self._data)


class _Mutation:
    def __init__(self, table: _Table, kind: str, patch):
        self._table, self._kind, self._patch = table, kind, patch
        self._preds = []

    def eq(self, col, val):
        self._preds.append(lambda r: r.get(col) == val)
        return self

    def execute(self):
        hit = [r for r in self._table.rows if all(p(r) for p in self._preds)]
        if self._kind == "update":
            for r in hit:
                r.update(self._patch)
        else:
            for r in hit:
                self._table.rows.remove(r)
        return _Result([dict(r) for r in hit])


class FakeSupabase:
    """Drop-in for the supabase-py client, backed by dicts. `.store` is the raw data."""

    def __init__(self, store: dict | None = None):
        self.store: dict[str, list[dict]] = store or {}

    def table(self, name: str) -> _Table:
        return _Table(self.store, name)


@pytest.fixture
def fake_supabase():
    return FakeSupabase()

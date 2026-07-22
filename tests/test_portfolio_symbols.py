"""Holdings are stored under the CANONICAL ticker (BUGS.md N1).

Found while verifying the H3 fix: the alerts pipeline was working again, but still raised nothing
for the only real holding — because it was stored as "TATA STEEL" (with a space), which matches no
row in `market_scan`, `instruments`, or anything else keyed on the NSE ticker. The row looked
perfectly fine in the Portfolio UI. Fixing the cron key alone would have left the feature just as
dead, and silently so.

The repo already had the resolver for exactly this ("Tata Steel" -> TATASTEEL); db/portfolio.py
simply did `.upper().strip()` instead of calling it.
"""

from __future__ import annotations

import pytest

from db import portfolio


@pytest.mark.net          # resolve_symbol calls Screener's free search API
@pytest.mark.parametrize("typed,want", [
    ("Tata Steel", "TATASTEEL"),
    ("TATA STEEL", "TATASTEEL"),
    ("tata steel", "TATASTEEL"),
    ("TATASTEEL", "TATASTEEL"),
    ("  infy  ", "INFY"),
    ("Reliance", "RELIANCE"),
])
def test_a_typed_company_name_is_stored_as_its_ticker(typed, want):
    assert portfolio.canonical_symbol(typed) == want


def test_an_empty_symbol_is_rejected():
    assert portfolio.canonical_symbol("") == ""
    assert portfolio.canonical_symbol("   ") == ""


def test_an_unresolvable_symbol_still_stores_rather_than_raising(monkeypatch):
    """Best-effort: a resolver outage must not stop someone saving a holding."""
    import data_pipeline.resolve as r
    monkeypatch.setattr(r, "resolve_symbol", lambda _q: (_ for _ in ()).throw(RuntimeError()))
    assert portfolio.canonical_symbol("  weird-thing ") == "WEIRD-THING"


@pytest.mark.db
@pytest.mark.net
def test_every_stored_holding_is_canonical():
    """A non-canonical holding is invisible to the monitor — the bug this file exists for."""
    from db import alerts

    for user_id in alerts.all_portfolio_user_ids():
        for h in portfolio.list_holdings(user_id):
            sym = h["symbol"]
            assert sym == portfolio.canonical_symbol(sym), (
                f"{sym!r} is not canonical — alerts and tools will never match it")

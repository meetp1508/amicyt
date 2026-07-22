"""RLS is actually ON in the real database (BUGS.md M6). Requires SUPABASE_*.

Enabling RLS and switching the code to the service-role client had to land together: RLS alone
would have made log_interaction() silently no-op (it swallows exceptions), losing the
interaction_id that 👍/👎 feedback depends on. These tests assert both halves.
"""

from __future__ import annotations

import pytest

from db.client import (
    get_supabase,
    get_supabase_admin,
    log_interaction,
    recent_interactions,
    save_feedback,
)

pytestmark = pytest.mark.db

PRIVATE_TABLES = ["interaction_log", "conversations", "messages",
                  "portfolio", "user_context", "alerts", "users"]
PUBLIC_TABLES = ["instruments", "price_history", "fundamentals", "news_items", "market_scan"]


@pytest.mark.parametrize("table", PRIVATE_TABLES)
def test_anon_key_is_denied_private_tables(table):
    """The publishable key is designed to be safe to expose — so it must see nothing personal."""
    try:
        rows = get_supabase().table(table).select("*").limit(1).execute().data
    except Exception:
        return                      # a hard RLS error is an equally good outcome
    assert rows == [], f"anon key can still read {table}"


@pytest.mark.parametrize("table", PUBLIC_TABLES)
def test_anon_key_still_reads_the_public_cache(table):
    """The cache tables must stay anon-readable — the tools depend on it."""
    get_supabase().table(table).select("*").limit(1).execute()


def test_interaction_logging_still_works_end_to_end():
    """The half of M6 that would fail silently if the client switch had been forgotten."""
    iid = log_interaction(
        "_TEST_ qa harness — safe to delete",
        tools_called=["get_price_history"],
        final_response="_TEST_ response",
        extracted_intent={"question_type": "price"},
        trace={"llm_calls": 1, "total_tokens": 10, "route": "focused",
               "total_latency_ms": 5, "model_version": "test"},
    )
    try:
        assert iid is not None, "log_interaction returned None — RLS is blocking the write"

        save_feedback(iid, "up")
        row = next(r for r in recent_interactions(limit=20) if r["id"] == iid)
        assert row["feedback"] == "up"
        assert row["route"] == "focused"           # the A1 trace columns still round-trip
    finally:
        get_supabase_admin().table("interaction_log").delete().eq("id", iid).execute()

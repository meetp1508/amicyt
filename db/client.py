"""Shared Supabase client — the single place connection logic lives.

Imported by orchestrator/tools.py and the data_pipeline/* scripts so there is
exactly one source of truth for how we reach the database.

Two access paths:
  - get_supabase(): PostgREST client (reads/writes rows) — used by the tools.
  - get_pg_connection(): direct Postgres (DDL / bulk ops) — used for schema + pipelines.
"""

from __future__ import annotations

import os
from functools import lru_cache

from dotenv import load_dotenv

load_dotenv()


@lru_cache(maxsize=1)
def get_supabase():
    """Return a cached Supabase (PostgREST) client from SUPABASE_URL / SUPABASE_KEY.

    This uses the publishable/anon key — fine for the public cache tables (prices, news, …),
    but it is BLOCKED by RLS from the private chat tables. Use get_supabase_admin() for those.
    """
    from supabase import create_client

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL / SUPABASE_KEY missing — fill them in .env")
    return create_client(url, key)


@lru_cache(maxsize=1)
def get_supabase_admin():
    """Service-role Supabase client for PRIVATE data (conversations/messages).

    The service key bypasses RLS, so it must stay server-side only (never sent to a browser).
    Streamlit runs server-side, so it's safe there. Set SUPABASE_SERVICE_KEY in .env / secrets
    (Supabase → Project Settings → API → service_role key, i.e. the `sb_secret_...` value).
    """
    from supabase import create_client

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_SERVICE_KEY missing — add the service_role key to .env for saved chats "
            "(Supabase → Project Settings → API → service_role).")
    return create_client(url, key)


def _project_ref() -> str:
    """Extract the project ref from SUPABASE_URL (https://<ref>.supabase.co)."""
    url = os.environ["SUPABASE_URL"]
    return url.split("://", 1)[1].split(".", 1)[0]


def get_pg_connection(connect_timeout: int = 10):
    """Return a direct psycopg2 Postgres connection (for DDL / bulk work).

    Uses the direct host db.<ref>.supabase.co (IPv6). If an IPv4-only path is ever
    needed, switch to the session pooler host aws-0-<region>.pooler.supabase.com
    with user postgres.<ref>.
    """
    import psycopg2

    ref = _project_ref()
    return psycopg2.connect(
        host=f"db.{ref}.supabase.co",
        port=5432,
        user="postgres",
        password=os.environ["SUPABASE_DB_PASSWORD"],
        dbname="postgres",
        connect_timeout=connect_timeout,
    )


PAGE_SIZE = 1000   # PostgREST's own ceiling; asking for more per request achieves nothing.


def select_all(query) -> list[dict]:
    """Run a PostgREST select to EXHAUSTION, paging past the 1000-row response cap.

    Supabase caps every response at 1000 rows, and it does so SILENTLY — `.execute().data` just
    comes back short. That is the worst possible failure mode for the callers here:

      * a price series read ascending would silently become the OLDEST 1000 sessions, so the
        model would compute today's indicators on years-old data and report a stale as_of;
      * `instruments` would silently truncate, so the daily refresh and the nightly scan would
        quietly shrink to a prefix of the universe;
      * `backfill_outcomes` would only ever resolve the first 1000 pending predictions.

    Pass an UNEXECUTED query builder (no .limit(), no .range()):

        select_all(sb.table("price_history").select("date,close").eq("instrument_id", 7)
                   .order("date"))
    """
    rows: list[dict] = []
    while True:
        page = query.range(len(rows), len(rows) + PAGE_SIZE - 1).execute().data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows


# --- instrument types -------------------------------------------------------
# 'stock' (a tradable company) | 'sector_index' (NIFTY_BANK…) | 'market_index' (Nifty 50, India VIX).
# Indices live in instruments/price_history like stocks so the pipeline can reuse one code path.
def is_stock(instrument: dict) -> bool:
    """True only for a TRADABLE COMPANY row — an ALLOWLIST, deliberately.

    Callers that enumerate the universe used to test `instrument_type != 'sector_index'`. That is
    a denylist over a set that grows: the day v4 added market indices, Nifty 50 and India VIX
    would have become "stocks" — and the nightly scan would have offered India VIX in answer to
    "which stocks look strong right now?". Ask what a row IS, never what it isn't.

    instrument_type is NULL on rows written before the column existed; those are stocks.
    """
    return (instrument.get("instrument_type") or "stock") == "stock"


def get_instrument_id(symbol: str) -> int | None:
    """Return instruments.id for `symbol`, or None if it isn't in the table yet.

    Use this for lookups that must NOT create a row (e.g. before we've confirmed the
    symbol actually has price data), so bogus tickers don't pollute the instrument universe.
    """
    symbol = symbol.upper().strip()
    res = get_supabase().table("instruments").select("id").eq(
        "symbol", symbol).limit(1).execute()
    return res.data[0]["id"] if res.data else None


def get_or_create_instrument(symbol: str, name: str | None = None,
                             sector: str | None = None,
                             instrument_type: str | None = None) -> int:
    """Return instruments.id for `symbol`, inserting the row if it doesn't exist.

    Every cache table references instruments(id), so tools resolve a symbol to an id
    here before reading/writing price_history / fundamentals / news_items / predictions.

    `instrument_type` is 'stock' (default in the DB) or 'sector_index' (master-plan-v3 Phase 1).
    When a stock row is created without an explicit sector, we best-effort auto-tag it from the
    constituent map (data_pipeline.sectors) so every symbol we touch carries a sector.
    """
    sb = get_supabase()
    symbol = symbol.upper().strip()

    existing = sb.table("instruments").select("id").eq("symbol", symbol).limit(1).execute()
    if existing.data:
        return existing.data[0]["id"]

    if sector is None and instrument_type != "sector_index":
        try:  # best-effort auto-tag; never block instrument creation on it
            from data_pipeline.sectors import sector_for
            sector = sector_for(symbol)
        except Exception:
            sector = None

    row = {"symbol": symbol}
    if name is not None:
        row["name"] = name
    if sector is not None:
        row["sector"] = sector
    if instrument_type is not None:
        row["instrument_type"] = instrument_type
    inserted = sb.table("instruments").insert(row).execute()
    return inserted.data[0]["id"]


# --- Improvement Loop 1: interaction logging + feedback ---------------------
# Columns added by agentic-roadmap-v2 Tier-A A1 (observability). Kept as a named tuple of keys so
# an insert can be retried WITHOUT them when the migration hasn't been applied to this database yet.
_TRACE_COLUMNS = ("total_latency_ms", "llm_calls", "prompt_tokens", "completion_tokens",
                  "total_tokens", "tool_timings", "model_version", "route")

# Everything a database that predates a migration might not have. The insert is retried without
# these rather than losing the row (and the interaction_id that 👍/👎 feedback needs).
_OPTIONAL_COLUMNS = _TRACE_COLUMNS + ("session_id",)

# interaction_log is PERSONAL DATA (user_input / final_response are the same content as
# `messages`), so it now has RLS on and is reached through the SERVICE-ROLE client like every
# other private table — not the publishable key, which is designed to be safe to expose and would
# therefore have handed out every question every user ever asked. See db/schema.sql.
_log_client = get_supabase_admin


def log_interaction(user_input: str, tools_called: list[str] | None = None,
                    final_response: str | None = None,
                    extracted_intent: dict | None = None,
                    answer_audit: dict | None = None,
                    trace: dict | None = None,
                    session_id: str | None = None) -> int | None:
    """Insert one row into interaction_log, returning its id (best-effort).

    `extracted_intent` is the Phase-0 heuristic intent (orchestrator/intent.py); `answer_audit`
    is the Phase-0 reflection diagnostic (orchestrator/verify.py); `trace` is the Tier-A A1
    cost/latency trace from orchestrator.model.ask_traced(). `session_id` (master-plan-v4 P0)
    ties the turns of one conversation together so it survives a Render cold start.

    Never let logging break the user's answer. If the optional columns don't exist yet (schema.sql
    not re-applied), the first insert fails — so we retry once WITHOUT them rather than lose the
    row and, with it, the interaction_id that 👍/👎 feedback needs. Returns None only if both fail.
    """
    row = {
        "user_input": user_input,
        "extracted_intent": extracted_intent,
        "tools_called": tools_called or [],
        "final_response": final_response,
        "answer_audit": answer_audit,
    }
    if trace:
        row.update({k: trace.get(k) for k in _TRACE_COLUMNS})
    if session_id:
        row["session_id"] = session_id

    try:
        res = _log_client().table("interaction_log").insert(row).execute()
        return res.data[0]["id"] if res.data else None
    except Exception:
        if not any(k in row for k in _OPTIONAL_COLUMNS):
            return None      # nothing optional to strip — the failure is something else
    try:  # retry without the post-migration columns — the database predates them
        base = {k: v for k, v in row.items() if k not in _OPTIONAL_COLUMNS}
        res = _log_client().table("interaction_log").insert(base).execute()
        return res.data[0]["id"] if res.data else None
    except Exception:
        return None


def save_feedback(interaction_id: int, feedback: str) -> None:
    """Attach thumbs-up/down (or free-text) feedback to a logged interaction (best-effort)."""
    try:
        _log_client().table("interaction_log").update(
            {"feedback": feedback}).eq("id", interaction_id).execute()
    except Exception:
        pass


def recent_interactions(limit: int = 100) -> list[dict]:
    """Newest interaction_log rows with their A1 traces — backs /admin/traces (Tier-A A2).

    Read-only and best-effort ([] on any failure). Service-role, like every other private table.
    """
    cols = ("id,created_at,user_input,final_response,tools_called,extracted_intent,"
            "answer_audit,feedback," + ",".join(_TRACE_COLUMNS))
    try:
        res = (_log_client().table("interaction_log").select(cols)
               .order("id", desc=True).limit(limit).execute())
        return res.data or []
    except Exception:
        return []

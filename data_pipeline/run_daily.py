"""Daily pipeline entrypoint (Step 5) — run by the GitHub Actions cron.

Two jobs:
  1. Refresh cached-symbol PRICES (cheap, no API cost) so popular symbols stay current.
  2. Ping Supabase so the free tier never auto-pauses — even if nothing is cached yet.

News and fundamentals stay on-demand: their per-symbol embedding/scrape cost shouldn't run
for every cached symbol every day, and their freshness checks already refresh them when asked.
"""

from __future__ import annotations

import os
import sys
import traceback

from data_pipeline.backfill_names import main as backfill_names
from data_pipeline.ingest_prices import ensure_market_indices, refresh_cached_symbols
from db.client import get_supabase
from prediction_engine.evaluate import backfill_outcomes


def keep_alive_ping() -> int:
    """Trivial read so Supabase registers activity. Returns the instruments count."""
    res = get_supabase().table("instruments").select("id", count="exact").limit(1).execute()
    return res.count or 0


def _stage(label: str, fn, *, requires: str | None = None) -> None:
    """Run one optional stage, telling SKIPPED and BROKEN apart.

    They used to look identical — both printed "skipped (non-fatal)". So when the daily cron was
    missing SUPABASE_SERVICE_KEY, the portfolio monitor raised on every single run, the message
    scrolled past as if it were routine, and the whole alerts feature sat dead in production
    without anyone noticing. A stage that is not CONFIGURED is a quiet skip; a stage that is
    configured and still blows up is loud, and fails the job.
    """
    if requires and not os.environ.get(requires):
        print(f"⏭  {label}: skipped — {requires} is not set (feature disabled).")
        return
    try:
        print(f"✓  {label}: {fn()}")
    except Exception:
        print(f"❌ {label}: FAILED —", file=sys.stderr)
        traceback.print_exc()
        raise


def main() -> None:
    n_instruments = keep_alive_ping()
    print(f"Supabase alive — {n_instruments} instruments cached.")
    # v4: the market frame (Nifty 50 + India VIX) is a cached instrument like any other now, so it
    # must exist BEFORE the refresh/scan that read it. Idempotent — creates on first run only.
    _stage("Market indices", lambda: f"{ensure_market_indices()} rows written")
    # Names for any instrument that still lacks one. This is what lets a tool payload say WHICH
    # company it resolved to, so the model can catch itself answering about the wrong one. Out of
    # band on purpose — resolving names in the request path rate-limits Screener (see
    # resolve.backfill_name). Bounded per run: normally a no-op costing one query.
    _stage("Company names", lambda: f"{backfill_names(apply=True, limit=40)} name(s) written")
    rows = refresh_cached_symbols()
    print(f"Refreshed prices: {rows} rows written.")
    # Loop 2: prices are now fresh, so fill in any prediction outcomes that have matured.
    filled = backfill_outcomes()
    print(f"Backfilled {filled} matured prediction outcome(s).")

    # Discovery: refresh the precomputed market scan that backs scan_market. Prices are now fresh,
    # so rank the curated universe here (never in the chat path).
    from data_pipeline.monitor import run as run_monitor
    from data_pipeline.run_scan import main as run_scan

    _stage("Market scan", lambda: f"{run_scan()} rows written")
    # Phase 2 (autonomous alerts): the scan is fresh, so check each user's holdings for bearish
    # setups. Needs the service-role key — `portfolio`/`alerts` are RLS-protected.
    _stage("Portfolio monitor", lambda: f"{run_monitor()} alert(s) raised",
           requires="SUPABASE_SERVICE_KEY")


if __name__ == "__main__":
    main()

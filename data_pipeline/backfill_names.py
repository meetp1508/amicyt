"""Fill `instruments.name` for cached symbols that don't have one yet.

Backs the `company_name` field that `orchestrator.model._dispatch` stamps on every per-symbol
tool payload. That field is the only thing in a tool result that can reveal a MIS-RESOLUTION:
asked about "SBI Funds" and answered with SBIN, every number is real, the payload is healthy,
and the symbol looks plausible — only the company name ("State Bank of India") gives it away.
See tests/test_new_listing_resolution.py for the bug that made this necessary.

Why a batch job and not a lazy lookup: `company_name` runs on every tool result, so resolving a
missing name inline would put a Screener call in the request path. Screener rate-limits, and the
first thing that breaks under it is the unrelated *price-repair* fetch that shares the host — a
failure that surfaces nowhere near this file. Names are cheap and almost static, so they get
filled out of band instead: here for the existing backlog, and in `ingest_symbol` for every
instrument created from now on.

Idempotent: only rows with a NULL/empty name are touched, so re-running costs one query.

    python -m data_pipeline.backfill_names            # dry run — prints what it would write
    python -m data_pipeline.backfill_names --apply
"""

from __future__ import annotations

import sys
import time

from data_pipeline.resolve import backfill_name
from db.client import get_supabase, select_all

SLEEP_SECONDS = 0.4   # be a good citizen with Screener's free search API


def main(apply: bool = False, limit: int | None = None) -> int:
    """Resolve and store a company name for every unnamed instrument. Returns rows written."""
    rows = select_all(get_supabase().table("instruments").select("symbol,name,instrument_type"))
    # An index has no company name to look up — NIFTY50 is not a listed company.
    pending = [r for r in rows
               if not (r.get("name") or "").strip()
               and (r.get("instrument_type") or "stock") == "stock"]
    if limit:
        pending = pending[:limit]
    print(f"{len(rows)} instruments, {len(pending)} without a name.")

    written = 0
    for i, row in enumerate(pending, 1):
        symbol = row["symbol"]
        if not apply:
            print(f"  [dry run] would resolve {symbol}")
            continue
        name = backfill_name(symbol)
        if name:
            written += 1
            print(f"  [{i}/{len(pending)}] {symbol} -> {name}")
        else:
            # Not an error worth failing on: a delisted or BSE-numeric symbol may simply have no
            # Screener page any more. A missing name degrades to "no company_name in the payload".
            print(f"  [{i}/{len(pending)}] {symbol} -> (no match, left null)")
        time.sleep(SLEEP_SECONDS)
    return written


if __name__ == "__main__":
    n = main(apply="--apply" in sys.argv)
    print(f"Wrote {n} name(s).")

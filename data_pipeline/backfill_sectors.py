"""One-off backfill for the sector foundation (master-plan-v3 Phase 1).

Two passes, both idempotent and safe to re-run:
  1. INDICES: ingest ~2y of price history for every sector index in the registry
     (data_pipeline/sector_indices.csv), so get_sector_overview can run the model against them.
     Prints which yfinance tickers returned no data.
  2. TAGGING: set instruments.sector for already-cached stocks that don't have one yet, from
     scan_universe.csv (always) plus a best-effort niftyindices ind_nifty500list.csv wide pass
     (skipped silently if the download is blocked — the app still works on the scan_universe tags).

Run:  python -m data_pipeline.backfill_sectors
"""

from __future__ import annotations

from data_pipeline.ingest_prices import ingest_index
from data_pipeline.sectors import constituent_map, niftyindices_map, registry
from db.client import get_supabase, is_stock


def ingest_indices() -> None:
    """Ingest price history for every registered sector index. Reports failures."""
    reg = registry()
    print(f"Ingesting {len(reg)} sector indices...")
    ok, failed = 0, []
    for r in reg:
        try:
            rows = ingest_index(r["symbol"], r["yf_ticker"])
        except Exception as e:
            rows = 0
            print(f"  ! {r['symbol']} ({r['yf_ticker']}): {e}")
        if rows:
            ok += 1
            print(f"  ✓ {r['symbol']:18s} {r['yf_ticker']:22s} {rows} rows")
        else:
            failed.append(f"{r['symbol']}({r['yf_ticker']})")
    print(f"Indices: {ok} ingested, {len(failed)} empty{': ' + ', '.join(failed) if failed else ''}")


def tag_instruments() -> int:
    """Set instruments.sector for cached stocks. Returns rows updated.

    scan_universe.csv is AUTHORITATIVE — its labels are aligned to the sector INDICES (e.g. banks
    are 'Bank', matching NIFTY_BANK, not NSE's coarse 'Financial Services'), and match market_scan.
    So scan_universe always wins for its symbols (idempotently corrected on re-run); the coarser
    niftyindices map only fills the long tail of symbols scan_universe doesn't cover.
    """
    sb = get_supabase()
    rows = (sb.table("instruments")
            .select("id,symbol,sector,instrument_type").execute().data or [])

    uni = constituent_map()                          # scan_universe: index-aligned, authoritative
    wide = niftyindices_map()                         # niftyindices: coarse, long-tail only

    updated = 0
    for r in rows:
        if not is_stock(r):       # indices (sector AND market) carry no sector tag
            continue
        sym = r["symbol"].upper().strip()
        current = r.get("sector")
        if sym in uni:
            target = uni[sym]                         # authoritative — force it even if already set
        elif not current:
            target = wide.get(sym)                    # untagged tail — best-effort coarse label
        else:
            target = None                             # keep a good existing tag we can't improve
        if not target or target == current:
            continue
        try:
            sb.table("instruments").update({"sector": target}).eq("id", r["id"]).execute()
            updated += 1
        except Exception as e:
            print(f"  ! tag {r['symbol']}: {e}")
    print(f"Tagged/corrected {updated} instrument(s) with a sector.")
    return updated


def main() -> None:
    ingest_indices()
    tag_instruments()


if __name__ == "__main__":
    main()

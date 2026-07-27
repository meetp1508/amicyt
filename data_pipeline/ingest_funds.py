"""Fetch + cache mutual-fund NAV data — master-plan-v6 §4.

The fund analogue of ingest_prices.py, and it deliberately reuses the same storage: a fund is an
`instruments` row (type 'mutual_fund', symbol 'MF:<amfi_code>') and its NAV history goes into
`price_history` as `close`. That is not a shortcut — it is what lets every cached-close reader
(portfolio valuation, get_price_history) value a fund with zero new code.

What is fund-specific lives in `fund_details`: the metadata, and the CAGRs COMPUTED from the NAV
series (pure arithmetic, checkable — no new data source, exactly like the value screen derives
Graham from the P&L page). The one thing the free feed does NOT give is the expense ratio; it is
stored NULL and the tool reports it as un-evaluated rather than guessing.

Source: mfapi.in for the per-scheme NAV HISTORY (CAGR needs the full series); the scheme NAME index
is AMFI's dump (see resolve_fund.py). Fetch-live-then-cache per scheme, with a freshness gate so a
scheme asked about twice in a day fetches once (hard-rule #6).
"""

from __future__ import annotations

import datetime as dt

import pandas as pd

from data_pipeline.resolve_fund import (
    amfi_code_from_symbol, fetch_scheme, _plan_of, symbol_for_code,
)
from db.client import get_instrument_id, get_or_create_instrument, get_supabase

FRESH_HOURS = 12          # NAV updates once per business day; re-fetching within 12h is wasteful
# ~20 years of NAVs. Raised from 6y (which capped every return at 5y and made "10-year return" and
# "since inception" unanswerable — BUGS M15) to the practical span of the whole Indian MF industry,
# so any horizon a user asks for can be computed from the cached NAV series. Funds are few and
# cache-first, so the extra rows (~250/yr per fund) are a bounded, one-time cost.
HISTORY_CAP_DAYS = 20 * 366


def _nav_series(data: list[dict]) -> pd.DataFrame:
    """mfapi's [{date:'DD-MM-YYYY', nav:'..'}] (newest-first) -> a clean date-ascending frame."""
    rows = []
    for d in data:
        try:
            rows.append((dt.datetime.strptime(d["date"], "%d-%m-%Y").date(), float(d["nav"])))
        except (KeyError, ValueError, TypeError):
            continue
    if not rows:
        return pd.DataFrame(columns=["date", "nav"])
    df = pd.DataFrame(rows, columns=["date", "nav"]).sort_values("date").reset_index(drop=True)
    return df[df["nav"] > 0]


def _cagr(df: pd.DataFrame, years: int) -> float | None:
    """Annualised return over the last `years`, from the NAV nearest `years` ago. None if too young.

    (nav_now / nav_then) ** (1/years) - 1, as a percentage. Uses the NAV on-or-before the target
    date (the nearest earlier session), so a non-trading target day doesn't lose the whole horizon.
    Refuses if the fund's history doesn't actually reach back `years` (a 2-year-old fund has no 3y
    CAGR) — a shorter series must NEVER be annualised as if it were the full horizon.
    """
    if df.empty:
        return None
    latest_date, latest_nav = df.iloc[-1]["date"], df.iloc[-1]["nav"]
    target = latest_date - dt.timedelta(days=round(years * 365.25))
    earlier = df[df["date"] <= target]
    if earlier.empty:
        return None                     # history doesn't reach back this far — no CAGR, not a guess
    then_nav = earlier.iloc[-1]["nav"]
    # Guard the actual span: if the nearest point is far short of the horizon, don't annualise it.
    span_years = (latest_date - earlier.iloc[-1]["date"]).days / 365.25
    if span_years < years * 0.9 or then_nav <= 0:
        return None
    return round(((latest_nav / then_nav) ** (1 / span_years) - 1) * 100, 2)


def _is_fresh(instrument_id: int) -> bool:
    """True if fund_details was refreshed within FRESH_HOURS — skip the re-fetch."""
    try:
        rows = (get_supabase().table("fund_details").select("fetched_at")
                .eq("instrument_id", instrument_id).limit(1).execute().data or [])
    except Exception:
        return False
    if not rows or not rows[0].get("fetched_at"):
        return False
    try:
        fetched = dt.datetime.fromisoformat(str(rows[0]["fetched_at"]).replace("Z", "+00:00"))
    except ValueError:
        return False
    age = dt.datetime.now(dt.timezone.utc) - fetched
    return age < dt.timedelta(hours=FRESH_HOURS)


def ingest_fund(amfi_code_or_symbol: str, force: bool = False) -> int | None:
    """Fetch a scheme's NAV history + metadata and cache it. Returns the instrument_id, or None.

    Idempotent and cache-first: if the fund is fresh (<12h) this is a no-op that just returns the id.
    Creates the `instruments` row (type 'mutual_fund') only once NAV data is confirmed, so a bogus
    code never leaves a dead row behind — the same rule ingest_symbol follows.

    `force=True` bypasses the freshness gate to REFETCH the full NAV history. It exists for the
    on-demand case where a fund was cached under the OLD 6-year window and a user now asks for a
    10-year (or since-inception) return: the deeper history has to be pulled once so the horizon can
    be computed. Callers use it only when the cached window is provably too shallow, so it stays rare.
    """
    code = amfi_code_from_symbol(amfi_code_or_symbol) or str(amfi_code_or_symbol).strip()
    if not code.isdigit():
        return None
    symbol = symbol_for_code(code)

    existing_id = get_instrument_id(symbol)
    if existing_id is not None and not force and _is_fresh(existing_id):
        return existing_id

    scheme = fetch_scheme(code)
    if not scheme:
        return None
    meta = scheme.get("meta") or {}
    df = _nav_series(scheme.get("data") or [])
    if df.empty:
        return None

    plan, option = _plan_of(meta.get("scheme_name") or "")
    instrument_id = existing_id or get_or_create_instrument(
        symbol, name=meta.get("scheme_name"), instrument_type="mutual_fund")

    # NAV history -> price_history as `close` (bounded window). open/high/low stay null — a fund has
    # only a NAV — and close_source marks it so a NAV is never mistaken for an exchange close.
    cutoff = df.iloc[-1]["date"] - dt.timedelta(days=HISTORY_CAP_DAYS)
    recent = df[df["date"] >= cutoff]
    nav_rows = [{"instrument_id": instrument_id, "date": r.date.isoformat(),
                 "open": None, "high": None, "low": None, "close": float(r.nav),
                 "volume": None, "close_source": "amfi_nav"}
                for r in recent.itertuples(index=False)]
    for i in range(0, len(nav_rows), 500):
        get_supabase().table("price_history").upsert(
            nav_rows[i:i + 500], on_conflict="instrument_id,date").execute()

    _upsert_fund_details(instrument_id, code, meta, df, plan, option)
    return instrument_id


def _upsert_fund_details(instrument_id: int, code: str, meta: dict, df: pd.DataFrame,
                         plan: str | None, option: str | None) -> None:
    """Write the metadata + computed CAGRs. Degrades to price_history only on an un-migrated DB."""
    row = {
        "instrument_id": instrument_id,
        "amfi_code": code,
        "scheme_name": meta.get("scheme_name"),
        "fund_house": meta.get("fund_house"),
        "category": meta.get("scheme_category"),
        "scheme_type": meta.get("scheme_type"),
        "plan": plan,
        "option": option,
        "isin": meta.get("isin_growth"),
        "expense_ratio": None,          # not published by the free feed — reported un-evaluated
        "cagr_1y": _cagr(df, 1),
        "cagr_3y": _cagr(df, 3),
        "cagr_5y": _cagr(df, 5),
        "nav_as_of": df.iloc[-1]["date"].isoformat(),
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    try:
        get_supabase().table("fund_details").upsert(row, on_conflict="instrument_id").execute()
    except Exception as e:
        # An un-migrated DB (no fund_details table) still has the NAV in price_history, so the fund
        # is valuable/valuably-priced — just without CAGRs until db/migrate_funds.py is applied.
        print(f"[ingest_funds] fund_details upsert skipped for {code} ({e})")


def refresh_fund(symbol: str) -> int:
    """Daily-cron entry: refresh one fund's NAV + CAGRs. Returns rows touched (0 or 1-ish)."""
    return 1 if ingest_fund(symbol) is not None else 0


if __name__ == "__main__":
    import sys

    code = sys.argv[1] if len(sys.argv) > 1 else "122639"
    iid = ingest_fund(code)
    print(f"ingested fund {code} -> instrument_id {iid}")

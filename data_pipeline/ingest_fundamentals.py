"""Fundamentals ingestion — backs get_fundamentals (Step 4).

Scrape Screener.in's public company page (no login) for a symbol, parse the standard
ratios it already computes (P/E, ROE, ROCE, market cap, book value, dividend yield) plus
latest annual Sales/Net Profit from the P&L table, and cache into Supabase `fundamentals`.
Screener does the ratio math — we read it, we don't derive it. All money values are ₹ crore.

**Consolidated, not standalone.** The page is fetched via data_pipeline.screener, which
prefers the CONSOLIDATED view — the one Screener shows by default and the one investors
quote. This module used to read the base `/company/{sym}/` URL, which serves STANDALONE
figures: for JSW Steel that meant reporting P/E 43.2 (real: 32.6) and ROE 8.38% (real:
10.2%), because the standalone entity excludes the subsidiaries. Companies with no
consolidated statements fall back to standalone, and the `basis` column records which was
read so the answer can say so.

**Also backs get_value_score** (value-investing.md, Tier 1). The same page carries ~12 fiscal years
of EPS / Net Profit / Dividend Payout, plus the balance sheet — so the Graham screen's inputs are
parsed here and cached into `fundamentals_annual` at ZERO extra network cost. What the page does NOT
carry is a current/non-current split, which is why Graham's current-ratio test cannot be evaluated
at all; see value-investing-notes.md → Tier 2 for the measurement behind that.

Best-effort: any field that fails to parse is stored as NULL rather than crashing the fetch.
Fundamentals move quarterly, so the freshness window is long (FRESHNESS_DAYS).
"""

from __future__ import annotations

import datetime as dt
import re

from bs4 import BeautifulSoup

from data_pipeline.screener import _num, fetch_company
from db.client import get_instrument_id, get_or_create_instrument, get_supabase

FRESHNESS_DAYS = 7

# Screener top-ratio label (lowercased) -> our column name.
_RATIO_MAP = {
    "stock p/e": "pe_ratio",
    "roe": "roe",
    "roce": "roce",
    "market cap": "market_cap",
    "book value": "book_value",
    "dividend yield": "dividend_yield",
}


def _parse_top_ratios(soup: BeautifulSoup) -> dict:
    """Pull the known ratios from ul#top-ratios (each field best-effort)."""
    out: dict = {}
    ul = soup.find("ul", id="top-ratios")
    if not ul:
        return out
    for li in ul.find_all("li"):
        name_el = li.find("span", class_="name")
        if not name_el:
            continue
        key = _RATIO_MAP.get(name_el.get_text(strip=True).lower())
        if not key:
            continue
        val_el = li.find("span", class_="number")
        out[key] = _num(val_el.get_text() if val_el else None)
    return out


def _row_label(cells) -> str:
    """The P&L/balance-sheet row's name, normalized ('Net Profit +' -> 'net profit')."""
    return cells[0].get_text(" ", strip=True).replace("\xa0", " ").rstrip("+").strip().lower()


# Screener's P&L row name (matched by prefix) -> our field. Banks say "Revenue" where a
# manufacturer says "Sales", so revenue has three accepted spellings.
_REVENUE_LABELS = ("sales", "revenue", "total income")
_PL_FIELDS = {
    "net profit": "net_profit",
    "eps in rs": "eps",                                 # ₹ per share — the Graham Number's input
    "dividend payout": "dividend_payout_pct",
}


def _parse_pl_series(soup: BeautifulSoup) -> list[dict]:
    """Every fiscal year in section#profit-loss, oldest first.

    [{period, revenue, net_profit, eps, dividend_payout_pct}, ...] — the multi-year record behind
    get_value_score's earnings-stability, dividend and 3-year-average-EPS criteria. Screener serves
    ~12 years on the same page the ratios come off, so this costs no extra fetch.

    A row whose cell count doesn't match the header is SKIPPED rather than zipped: zip() aligns from
    the left, so a short row would silently attribute recent figures to the earliest years.
    """
    section = soup.find("section", id="profit-loss")
    table = section.find("table") if section else None
    if not table:
        return []

    heads = [th.get_text(strip=True) for th in table.find("thead").find_all("th")]
    if len(heads) < 2:
        return []
    years = [{"period": h} for h in heads[1:]]          # heads[0] is the row-label column

    for tr in table.find("tbody").find_all("tr"):
        cells = tr.find_all("td")
        if not cells or len(cells) != len(heads):
            continue
        label = _row_label(cells)
        field = next((f for p, f in _PL_FIELDS.items() if label.startswith(p)), None)
        if field is None and any(label.startswith(w) for w in _REVENUE_LABELS):
            field = "revenue"
        if field is None:
            continue
        for year, cell in zip(years, cells[1:]):
            year.setdefault(field, _num(cell.get_text(strip=True)))
    return years


def _parse_pl(soup: BeautifulSoup) -> dict:
    """Latest annual period + revenue + net profit + EPS — i.e. the last year of the series."""
    series = _parse_pl_series(soup)
    return dict(series[-1]) if series else {}


# Screener's balance sheet gives AGGREGATES only, and one of them is a trap:
#   `Total Liabilities` is the BALANCE-SHEET TOTAL — it equals `Total Assets` and INCLUDES equity.
#   (INFY: Total Liabilities 154,288 == Total Assets 154,288.) It is NOT total liabilities in the
#   Graham sense, and NCAV computed off that row is nonsense. There is also no current/non-current
#   split anywhere on the free page, which is why get_value_score cannot evaluate Graham's current
#   ratio at all. See value-investing-notes.md → Tier 2.
# What IS real and usable: Borrowings, and equity (Equity Capital + Reserves).
_BS_FIELDS = {"equity capital": "equity_capital", "reserves": "reserves", "borrowings": "borrowings"}


def _parse_balance_sheet(soup: BeautifulSoup) -> dict:
    """Latest borrowings + shareholders' equity (₹ crore) from section#balance-sheet.

    `equity` is None unless BOTH components parsed — a partial sum would be a wrong number, and a
    wrong denominator is worse than a missing one. Banks often carry no `Borrowings` row at all,
    which is fine: the debt/equity test is inapplicable to them anyway (see value_score.py).
    """
    section = soup.find("section", id="balance-sheet")
    table = section.find("table") if section else None
    if not table:
        return {}

    found: dict = {}
    for tr in table.find("tbody").find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 2:
            continue
        label = _row_label(cells)
        field = next((f for p, f in _BS_FIELDS.items() if label.startswith(p)), None)
        if field and field not in found:
            found[field] = _num(cells[-1].get_text(strip=True))   # latest column

    cap, res = found.get("equity_capital"), found.get("reserves")
    return {
        "borrowings": found.get("borrowings"),
        # Reserves can be NEGATIVE (accumulated losses) — Vodafone Idea's are ₹-144,101 cr, which
        # makes total equity negative. That is kept as-is and handled at the ratio, not hidden here.
        "equity": (cap + res) if cap is not None and res is not None else None,
    }


# `period` is half the unique key (instrument_id, period), so it must be STABLE across fetches of
# the same data. It used to fall back to today's date when the P&L table failed to parse — which
# meant a new row was inserted on every single fetch instead of updating the old one, and the tool
# then reported `"period": "2026-07-11"` to the user as though it were a fiscal period.
UNKNOWN_PERIOD = "unknown"


def _fetch(symbol: str) -> dict | None:
    """Scrape Screener for `symbol`, consolidated where it exists. None if not a company.

    The ratios and the P&L are read off the SAME page, so `basis` describes both — they can
    never be silently mixed (consolidated P/E against standalone revenue).
    """
    page = fetch_company(symbol)
    if page is None:
        return None
    ratios = _parse_top_ratios(page.soup)
    if not ratios:                                       # no top-ratios => not a valid page
        return None
    series = _parse_pl_series(page.soup)
    latest = dict(series[-1]) if series else {}
    data = {**ratios, **latest, **_parse_balance_sheet(page.soup),
            "basis": page.basis, "annual": series}
    data.setdefault("period", UNKNOWN_PERIOD)
    return data


def has_fresh_fundamentals(instrument_id: int) -> bool:
    """True if fundamentals were fetched for this instrument within FRESHNESS_DAYS."""
    res = (get_supabase().table("fundamentals").select("fetched_at")
           .eq("instrument_id", instrument_id)
           .order("fetched_at", desc=True).limit(1).execute())
    if not res.data or not res.data[0].get("fetched_at"):
        return False
    last = dt.datetime.fromisoformat(res.data[0]["fetched_at"])
    return (dt.datetime.now(dt.timezone.utc) - last) < dt.timedelta(days=FRESHNESS_DAYS)


_MISSING_COL_RE = re.compile(r"Could not find the '([^']+)' column")


def _upsert_tolerating_missing_columns(table: str, row: dict, on_conflict: str) -> list[str]:
    """Upsert `row`, dropping any column this database does not have yet. Returns those dropped.

    schema.sql GROWS columns over time — the value screen added eps/borrowings/equity — and a
    deployment whose Supabase has not re-run it is missing them. PostgREST rejects the WHOLE
    upsert with PGRST204 over one unknown column, so `get_fundamentals`, which needs none of
    those three fields to answer, was failing outright for EVERY symbol on such a database.

    A partial cache row beats no answer: P/E, ROE and revenue are already parsed and cost
    nothing to store. Applying the migration simply restores the dropped fields — nothing here
    has to change. Only PGRST204 is swallowed; any other error still raises.
    """
    payload, dropped = dict(row), []
    for _ in range(len(row)):
        try:
            get_supabase().table(table).upsert(payload, on_conflict=on_conflict).execute()
            return dropped
        except Exception as e:
            missing = _MISSING_COL_RE.search(str(e))
            if missing is None or missing.group(1) not in payload:
                raise
            payload.pop(missing.group(1))
            dropped.append(missing.group(1))
    return dropped


def _upsert_annual(instrument_id: int, series: list[dict], basis: str | None,
                   fetched_at: str) -> None:
    """Cache the fiscal-year series behind get_value_score's multi-year criteria.

    Best-effort, like every field above: the annual record is a bonus on a page we already fetched,
    so a failure here must never cost the caller its fundamentals row. Rows with no usable figure
    are dropped — an all-NULL year would be counted as a break in an earnings streak it says
    nothing about.
    """
    rows = [
        {"instrument_id": instrument_id, "period": y["period"], "eps": y.get("eps"),
         "net_profit": y.get("net_profit"), "revenue": y.get("revenue"),
         "dividend_payout_pct": y.get("dividend_payout_pct"),
         "basis": basis, "fetched_at": fetched_at}
        for y in series
        if y.get("period") and any(y.get(k) is not None
                                   for k in ("eps", "net_profit", "revenue"))
    ]
    if not rows:
        return
    try:
        get_supabase().table("fundamentals_annual").upsert(
            rows, on_conflict="instrument_id,period").execute()
    except Exception:
        pass


def ingest_symbol(symbol: str) -> int:
    """Scrape Screener for `symbol` and upsert into fundamentals. Returns rows written.

    Mirrors Steps 1/3: never creates an instrument row until real data is found, and skips
    the scrape entirely when cached fundamentals are still fresh.
    """
    symbol = symbol.strip().upper()
    instrument_id = get_instrument_id(symbol)

    if instrument_id is not None and has_fresh_fundamentals(instrument_id):
        return 0

    data = _fetch(symbol)
    if data is None:
        return 0

    if instrument_id is None:
        instrument_id = get_or_create_instrument(symbol)

    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat()
    row = {
        "instrument_id": instrument_id,
        "period": data.get("period"),
        "pe_ratio": data.get("pe_ratio"), "roe": data.get("roe"),
        "revenue": data.get("revenue"), "net_profit": data.get("net_profit"),
        "roce": data.get("roce"), "market_cap": data.get("market_cap"),
        "book_value": data.get("book_value"), "dividend_yield": data.get("dividend_yield"),
        "basis": data.get("basis"),                      # 'consolidated' | 'standalone'
        # value-investing.md Tier 1 — the Graham Number's EPS, and the balance-sheet strength pair.
        "eps": data.get("eps"),
        "borrowings": data.get("borrowings"), "equity": data.get("equity"),
        "fetched_at": fetched_at,
    }
    _upsert_tolerating_missing_columns("fundamentals", row, "instrument_id,period")
    _upsert_annual(instrument_id, data.get("annual") or [], data.get("basis"), fetched_at)
    return 1

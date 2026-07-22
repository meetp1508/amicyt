"""Sector registry + constituent tagging (master-plan-v3 Phase 1).

Two jobs, both free and IP-agnostic:
  1. The SECTOR-INDEX REGISTRY (sector_indices.csv): maps each NSE sectoral index to a canonical
     instrument symbol (NIFTY_BANK …) and its raw yfinance ticker (^NSEBANK …). Sector indices are
     stored in instruments/price_history like any stock, so prediction_engine reuses the exact same
     pipeline against them (the doc's "architectural shortcut"). Used by get_sector_overview to find
     the index for a free-text sector, and by refresh_cached_symbols to refresh indices by ticker.
  2. CONSTITUENT TAGGING (sector_for): maps a stock symbol -> its sector label. The hot path
     (get_or_create_instrument) uses scan_universe.csv only — fast, network-free. The wider
     niftyindices pass is a batch job in backfill_sectors.py (best-effort network), not here.

Sector labels are kept CONSISTENT with scan_universe.csv (e.g. 'Metals', 'Financials') so the
market_scan 'top movers' filter and the constituent-median-P/E join line up on the same value.
"""

from __future__ import annotations

import io
import re
from functools import lru_cache
from pathlib import Path

import pandas as pd

_HERE = Path(__file__).resolve().parent
_REGISTRY_CSV = _HERE / "sector_indices.csv"
_UNIVERSE_CSV = _HERE / "scan_universe.csv"

# niftyindices Industry label -> our canonical sector label. Only the index-backed industries are
# forced onto a canonical bucket; anything else passes through so stocks still get an honest (if
# non-index) sector tag. 'power'->Energy and 'insurance'->Financials are defensible because those
# companies are literally constituents of Nifty Energy / Nifty Financial Services.
_NIFTY_INDUSTRY_MAP = {
    "financial services": "Financials",
    "information technology": "IT",
    "oil gas & consumable fuels": "Energy",
    "automobile and auto components": "Auto",
    "fast moving consumer goods": "FMCG",
    "healthcare": "Pharma",
    "metals & mining": "Metals",
    "realty": "Realty",
    "media entertainment & publication": "Media",
    "power": "Energy",
    "insurance": "Financials",
}
_NIFTY500_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

# Free-text user phrasing -> canonical sector label (the value used in the registry + instruments).
# Whatever a user types ("banking", "software", "oil & gas") maps to one canonical bucket.
_ALIASES = {
    "bank": "Bank", "banks": "Bank", "banking": "Bank", "psu bank": "PSU Bank",
    "public sector bank": "PSU Bank", "private bank": "Private Bank", "pvt bank": "Private Bank",
    "it": "IT", "tech": "IT", "technology": "IT", "software": "IT",
    "information technology": "IT",
    "pharma": "Pharma", "pharmaceutical": "Pharma", "pharmaceuticals": "Pharma",
    "healthcare": "Pharma", "health care": "Pharma",
    "auto": "Auto", "autos": "Auto", "automobile": "Auto", "automobiles": "Auto",
    "automotive": "Auto",
    "fmcg": "FMCG", "consumer staples": "FMCG", "consumer goods": "FMCG",
    "metal": "Metals", "metals": "Metals", "steel": "Metals", "mining": "Metals",
    "realty": "Realty", "real estate": "Realty", "property": "Realty",
    "energy": "Energy", "oil": "Energy", "oil & gas": "Energy", "oil and gas": "Energy",
    "power": "Energy", "gas": "Energy",
    "media": "Media", "entertainment": "Media",
    "financial": "Financials", "financials": "Financials", "finance": "Financials",
    "financial services": "Financials", "nbfc": "Financials", "fin services": "Financials",
    "infra": "Infrastructure", "infrastructure": "Infrastructure",
}


@lru_cache(maxsize=1)
def registry() -> list[dict]:
    """The sector-index registry rows: [{sector, symbol, yf_ticker, label}]. [] if the CSV is gone."""
    if not _REGISTRY_CSV.exists():
        return []
    df = pd.read_csv(_REGISTRY_CSV)
    out = []
    for _, r in df.iterrows():
        out.append({
            "sector": str(r["sector"]).strip(),
            "symbol": str(r["symbol"]).strip().upper(),
            "yf_ticker": str(r["yf_ticker"]).strip(),
            "label": str(r["label"]).strip() if "label" in df.columns else str(r["sector"]).strip(),
        })
    return out


def index_yf_tickers() -> dict[str, str]:
    """Canonical index symbol (NIFTY_BANK) -> raw yfinance ticker (^NSEBANK). For the daily refresh."""
    return {r["symbol"]: r["yf_ticker"] for r in registry()}


def resolve_sector(text: str) -> str | None:
    """Map free-text user input ('banking', 'IT sector', 'metals') to a canonical sector label.

    Returns None when nothing matches — and returning None is a perfectly good outcome: the tool
    then tells the user which sectors ARE covered, which beats confidently analysing the wrong one.

    **Matching is token-based, never substring.** The old loose pass did `if key in q`, and `it` is
    an alias key — so any word merely CONTAINING the letters i-t resolved to the IT sector:
    "utilities", "capital goods" and "hospitality" all returned Nifty IT, and the tool then reported
    that index's band, RSI, P/E and movers as if they were the user's sector. That is the same
    answer-about-the-wrong-thing failure that resolve.py works so hard to prevent for stocks.
    """
    if not text:
        return None
    q = " ".join(str(text).lower().split())
    for junk in (" sector", " index", " stocks", " space", " segment", " industry"):
        q = q.replace(junk, "")
    q = q.strip()
    if not q:
        return None

    if q in _ALIASES:                                 # exact alias, e.g. 'banking'
        return _ALIASES[q]
    sectors = {r["sector"].lower(): r["sector"] for r in registry()}
    if q in sectors:                                  # exact canonical name, e.g. 'financials'
        return sectors[q]

    # Loose pass: every word of the ALIAS must appear as a whole WORD of the query (a trailing
    # plural is fine) — so 'private banks' still resolves to Private Bank, while 'utilities' no
    # longer matches the alias 'it'. Longest alias first, so 'private bank' beats plain 'bank'.
    words = set(re.findall(r"[a-z&]+", q))

    def _covers(phrase: str) -> bool:
        return all(w in words or f"{w}s" in words or f"{w}es" in words
                   for w in phrase.split())

    for key in sorted(_ALIASES, key=len, reverse=True):
        if _covers(key):
            return _ALIASES[key]
    for low in sorted(sectors, key=len, reverse=True):
        if _covers(low):
            return sectors[low]
    return None


def sector_index(sector: str) -> dict | None:
    """Registry row for a CANONICAL sector label (as returned by resolve_sector), or None."""
    for r in registry():
        if r["sector"].lower() == sector.lower():
            return r
    return None


@lru_cache(maxsize=1)
def constituent_map() -> dict[str, str]:
    """symbol -> canonical sector, from scan_universe.csv (network-free hot path). {} if missing."""
    if not _UNIVERSE_CSV.exists():
        return {}
    df = pd.read_csv(_UNIVERSE_CSV)
    if "sector" not in df.columns:
        return {}
    out: dict[str, str] = {}
    for _, r in df.iterrows():
        sym = str(r["symbol"]).strip().upper()
        sec = r["sector"]
        if sym and isinstance(sec, str) and sec.strip():
            out[sym] = sec.strip()
    return out


def sector_for(symbol: str) -> str | None:
    """Canonical sector label for a stock symbol (best-effort, network-free), or None."""
    return constituent_map().get(symbol.strip().upper())


@lru_cache(maxsize=1)
def niftyindices_map() -> dict[str, str]:
    """symbol -> sector from niftyindices' free Nifty 500 constituent CSV ({} on any failure).

    NETWORK call (unlike constituent_map) — never used on the instrument-creation hot path. Its
    industry labels are COARSER than ours (all banks are 'Financial Services'), so callers must
    let scan_universe win; see full_sector_map().
    """
    try:
        import requests
        resp = requests.get(_NIFTY500_URL, headers=_UA, timeout=15)
        if resp.status_code != 200:
            print(f"  niftyindices download HTTP {resp.status_code} — skipping wide pass")
            return {}
        df = pd.read_csv(io.StringIO(resp.text))
        sym_col = next((c for c in df.columns if c.strip().lower() == "symbol"), None)
        ind_col = next((c for c in df.columns if c.strip().lower() == "industry"), None)
        if not sym_col or not ind_col:
            return {}
        out: dict[str, str] = {}
        for _, row in df.iterrows():
            sym = str(row[sym_col]).strip().upper()
            ind = str(row[ind_col]).strip()
            if not sym or not ind or ind.lower() == "nan":
                continue
            out[sym] = _NIFTY_INDUSTRY_MAP.get(ind.lower(), ind)
        print(f"  niftyindices: {len(out)} symbols mapped")
        return out
    except Exception as e:
        print(f"  niftyindices wide pass skipped (non-fatal): {e}")
        return {}


def full_sector_map() -> dict[str, str]:
    """symbol -> canonical sector, merging both sources with the CORRECT precedence.

    scan_universe.csv is authoritative (its labels are aligned to the sector INDICES — banks are
    'Bank', matching NIFTY_BANK, not NSE's coarse 'Financial Services'); niftyindices only fills the
    long tail. Shared by backfill_sectors (tagging the live DB) and train.py (offline training), so
    the model and the database agree on every symbol's sector.
    """
    merged = dict(niftyindices_map())      # coarse tail first
    merged.update(constituent_map())       # index-aligned labels win
    return merged

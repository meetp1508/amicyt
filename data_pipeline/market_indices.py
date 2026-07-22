"""Market-wide indices — master-plan-v4 "Accuracy 1: market-regime context".

Nifty 50 and India VIX, stored as `instruments` rows with instrument_type='market_index' and
cached in `price_history` exactly like the sector indices (data_pipeline/sectors.py). Two reasons
they belong in the database rather than being fetched live per process:

  * Resilience. prediction_engine.infer used to pull ^NSEI straight from yfinance on every
    session, so a yfinance blip meant NO predictions at all — every band, scan and sector view
    degraded to "insufficient history" until the fetch recovered. The DB is the cache that makes
    the market frame as durable as the price data it's joined against.
  * India VIX. There is nowhere else to put it, and it's the input v4 wants for "high VIX changes
    how much weight a technical signal deserves".

NSE's own endpoints are IP-blocked from datacenters (CLAUDE.md), so both come from yfinance, whose
raw tickers (^NSEI / ^INDIAVIX) don't follow the {symbol}.NS convention — hence the registry, same
as sectors.py. Verified reachable from this server, Render and GitHub Actions.
"""

from __future__ import annotations

NIFTY50 = "NIFTY50"
INDIAVIX = "INDIAVIX"

# canonical symbol -> {yf_ticker, label}. Deliberately tiny: this is the MARKET, not a universe.
REGISTRY: dict[str, dict[str, str]] = {
    NIFTY50: {"yf_ticker": "^NSEI", "label": "Nifty 50"},
    INDIAVIX: {"yf_ticker": "^INDIAVIX", "label": "India VIX"},
}


def index_yf_tickers() -> dict[str, str]:
    """canonical symbol -> raw yfinance ticker (mirrors sectors.index_yf_tickers)."""
    return {sym: row["yf_ticker"] for sym, row in REGISTRY.items()}


def label(symbol: str) -> str:
    """Human-facing name for a market index, e.g. 'Nifty 50'."""
    row = REGISTRY.get(symbol.upper().strip())
    return row["label"] if row else symbol

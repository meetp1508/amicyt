"""The tools still work end-to-end against the real Supabase + live sources.

This is the "did I break the actual product" net. The unit tests above prove each fix in
isolation; these prove get_price_history / get_prediction / get_fundamentals / search_news /
scan_market / get_sector_overview still return real, well-formed data after the rewiring.

Marked `db` + `net`: hits Supabase and yfinance/Screener. No Gemini, so no LLM quota is spent.
"""

from __future__ import annotations

import datetime as dt

import pytest

from data_pipeline.market_calendar import last_completed_session
from orchestrator import tools
from prediction_engine import infer

pytestmark = [pytest.mark.db, pytest.mark.net]

SYMBOL = "INFY"


def test_get_price_history_returns_real_dated_candles():
    out = tools.get_price_history(SYMBOL)
    assert "error" not in out, out
    assert out["symbol"] == SYMBOL and out["currency"] == "INR"
    assert out["latest_close"] > 0
    assert out["high_52w"] >= out["latest_close"] >= out["low_52w"]
    assert out["recent"] and all(c["close"] is not None for c in out["recent"])
    # Every price must be dated, and the freshness contract must be stated either way.
    dt.date.fromisoformat(out["as_of"])
    assert isinstance(out["is_current"], bool)
    if not out["is_current"]:
        assert "data_gap" in out, "a stale payload must say so"


def test_get_prediction_returns_a_band_and_never_a_probability():
    """The M3/C3 fixes must leave get_prediction actually WORKING, not just non-NaN."""
    out = tools.get_prediction(SYMBOL, horizon="6m")
    assert "error" not in out, out
    assert out["band"] in {"Very likely", "Likely", "Roughly an even chance",
                           "Unlikely", "Very unlikely"}

    # v4: inside the even-chance band there is NO lean — the model has no directional signal there,
    # and the regime evaluation measured its "leaning slightly positive" calls at 41% accuracy in a
    # bull tape. Outside the band, the band itself carries the direction. (tests/test_no_
    # manufactured_lean.py owns this rule; this live test just must not demand the old contract.)
    if out["band"] == infer.EVEN_CHANCE:
        assert out["direction"] is None
        assert "direction_note" in out
    else:
        assert out["direction"] in {"up", "down"}

    # Hard rule #1: the calibrated probability must never leave the module.
    flat = repr(out)
    assert "calibrated_probability" not in flat and "raw_score" not in flat
    assert "rank_score" not in flat

    ind = out["indicators"]
    assert ind["price"] > 0 and 0 <= ind["rsi_14"] <= 100
    assert ind["macd_state"] in {"bullish", "bearish"}


def test_get_prediction_is_current_after_the_m3_fix():
    """The whole point of M3: predict() must not answer from a weeks-old cache."""
    out = tools.get_prediction(SYMBOL, horizon="6m")
    as_of = dt.date.fromisoformat(out["as_of"])
    assert as_of >= last_completed_session(), (
        f"prediction is stale: as_of={as_of}, last session={last_completed_session()}")


def test_price_history_and_prediction_agree_on_the_session():
    """Before M3 these could disagree by weeks inside a single answer."""
    price = tools.get_price_history(SYMBOL)
    pred = tools.get_prediction(SYMBOL, horizon="6m")
    assert price["as_of"] == pred["as_of"], "two tools, two different 'today' — the M3 bug"
    assert pred["indicators"]["price"] == pytest.approx(price["latest_close"], rel=0.001)


def test_get_fundamentals_returns_real_ratios():
    out = tools.get_fundamentals(SYMBOL)
    assert "error" not in out, out
    assert out["unit"] == "crore" and out["basis"] in {"consolidated", "standalone"}
    assert out["pe_ratio"] and out["pe_ratio"] > 0


def test_search_news_returns_citable_headlines():
    out = tools.search_news(SYMBOL)
    assert out["articles"], out
    for a in out["articles"]:
        assert a["title"] and a["url"], "a headline must be verifiable"


def test_scan_market_returns_bands_but_never_the_rank_score():
    out = tools.scan_market(direction="up", horizon="6m", limit=5)
    assert out["results"], out
    assert "rank_score" not in repr(out), "the internal ranking score must never be surfaced"
    for r in out["results"]:
        assert r["symbol"] and r["confidence_band"]


def test_get_sector_overview_works_for_a_real_sector():
    out = tools.get_sector_overview("banking", horizon="6m")
    assert out.get("error") is None, out
    assert out["sector"] == "Bank"
    assert out["band"] or out.get("band_note")

"""master-plan-v4 "Accuracy 1: market-regime context".

Nifty 50 and India VIX became `instruments` rows (instrument_type='market_index'). That is a
load-bearing change, because four places used to identify a tradable stock by asking what it
ISN'T (`instrument_type != 'sector_index'`). Under that denylist, the day market indices arrived,
India VIX became a "stock" — and the nightly scan would have offered it in answer to "which stocks
look strong right now?". These tests pin the allowlist that replaced it.

The rest is display: the model has computed market-relative momentum since Step 2 but never showed
it, and VIX is context the analyst may weight by — never a thing that moves the band.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from data_pipeline import market_indices
from db.client import is_stock
from prediction_engine import infer


# --------------------------------------------------------------------- the allowlist
@pytest.mark.parametrize("row,expected", [
    ({"symbol": "INFY", "instrument_type": "stock"}, True),
    ({"symbol": "OLDROW"}, True),                                    # pre-migration NULL
    ({"symbol": "OLDROW", "instrument_type": None}, True),
    ({"symbol": "NIFTY_BANK", "instrument_type": "sector_index"}, False),
    ({"symbol": "NIFTY50", "instrument_type": "market_index"}, False),
    ({"symbol": "INDIAVIX", "instrument_type": "market_index"}, False),
    ({"symbol": "FUTURE", "instrument_type": "commodity_index"}, False),   # unknown ⇒ not a stock
])
def test_only_a_company_is_a_stock(row, expected):
    assert is_stock(row) is expected


def test_the_scan_universe_never_contains_an_index(monkeypatch, fake_supabase):
    """The regression this guards: 'which stocks look strong?' answering with India VIX."""
    from data_pipeline import run_scan

    fake_supabase.store["instruments"] = [
        {"symbol": "INFY", "instrument_type": "stock"},
        {"symbol": "TCS", "instrument_type": None},              # pre-migration row
        {"symbol": "NIFTY_BANK", "instrument_type": "sector_index"},
        {"symbol": "NIFTY50", "instrument_type": "market_index"},
        {"symbol": "INDIAVIX", "instrument_type": "market_index"},
    ]
    monkeypatch.setattr(run_scan, "get_supabase", lambda: fake_supabase)

    assert run_scan._cached_symbols() == ["INFY", "TCS"]


def test_the_registry_maps_both_market_indices():
    """Their yfinance tickers are ^-prefixed, so `{symbol}.NS` would silently fetch nothing."""
    assert market_indices.index_yf_tickers() == {"NIFTY50": "^NSEI", "INDIAVIX": "^INDIAVIX"}
    assert market_indices.label("NIFTY50") == "Nifty 50"


# --------------------------------------------------------------------- market-relative (display)
def test_market_relative_reports_the_features_the_model_already_had():
    """excess_ret_* have been model inputs since Step 2 — v4 is about finally SHOWING them."""
    feats = pd.DataFrame({
        "excess_ret_20d": [0.031],        # +3.1% vs the Nifty over a month
        "excess_ret_60d": [-0.082],
        "mkt_above_ma200": [1.0],
    })
    out = infer._market_relative(feats)

    assert out["index"] == "Nifty 50"
    assert out["vs_market_20d_pct"] == 3.1
    assert out["vs_market_60d_pct"] == -8.2
    assert out["market_trend"] == "Nifty above its 200-day MA"


def test_market_relative_survives_an_unknown_market_trend():
    feats = pd.DataFrame({"excess_ret_20d": [np.nan], "excess_ret_60d": [0.01],
                          "mkt_above_ma200": [np.nan]})
    out = infer._market_relative(feats)
    assert out["vs_market_20d_pct"] is None
    assert out["market_trend"] is None


# --------------------------------------------------------------------- VIX (display)
@pytest.mark.parametrize("level,expected", [
    (9.0, "calm"),        # below everything in the trailing year
    (14.0, "normal"),
    (40.0, "elevated"),
])
def test_the_vix_read_is_a_percentile_of_its_own_year_not_an_absolute(monkeypatch, level, expected):
    """A bare "12.25" is unreadable. What matters is where it sits in its own recent history."""
    year = pd.DataFrame({
        "date": pd.date_range("2025-07-01", periods=252, freq="D").date,
        "close": np.linspace(10.0, 20.0, 252),
    })
    year.loc[year.index[-1], "close"] = level

    monkeypatch.setattr(infer, "_index_closes", lambda s, min_rows=60: year)
    monkeypatch.setattr(infer, "last_completed_session", lambda: year["date"].iloc[-1])
    infer._cache["vix"] = {}

    out = infer._vix_regime()
    assert out["india_vix"] == round(level, 2)
    assert out["read"] == expected
    assert 0 <= out["percentile_1y"] <= 100
    assert "does NOT change the band" in out["note"]


def test_a_missing_vix_never_takes_a_prediction_down(monkeypatch):
    """VIX is context. If it isn't cached, the band still gets computed — it just isn't shown."""
    monkeypatch.setattr(infer, "_index_closes",
                        lambda s, min_rows=60: (_ for _ in ()).throw(RuntimeError("no VIX")))
    monkeypatch.setattr(infer, "last_completed_session", lambda: "2026-07-10")
    infer._cache["vix"] = {}

    assert infer._vix_regime() is None


def test_the_sector_pe_uses_the_allowlist_not_a_denylist(monkeypatch):
    """BUGS L10: _sector_median_pe was the last read left asking `instrument_type != 'sector_index'`.

    Harmless only by accident — indices and funds carry a NULL sector, so the `.eq("sector", …)`
    excluded them anyway. One tagged row of a new instrument_type would have quietly joined the
    sector's P/E constituents, which is exactly how India VIX once became a "stock". Ask what a
    row IS.
    """
    from orchestrator import tools

    rows = [{"id": 1, "instrument_type": "stock"},
            {"id": 2, "instrument_type": "stock"},
            {"id": 3, "instrument_type": "stock"},
            {"id": 4, "instrument_type": "market_index"},    # must never be a constituent
            {"id": 5, "instrument_type": "mutual_fund"},     # nor this
            {"id": 6, "instrument_type": "sector_index"}]
    seen = {}

    class _FakeSB:
        def table(self, name):
            self._t = name
            return self

        def select(self, *_a, **_k): return self
        def eq(self, *_a): return self

        def in_(self, _col, ids):
            seen["ids"] = list(ids)
            return self

        def order(self, *_a, **_k): return self

        def execute(self):
            data = rows if self._t == "instruments" else [
                {"instrument_id": i, "pe_ratio": 20.0 + i, "fetched_at": "2026-07-01"}
                for i in seen.get("ids", [])]
            return type("R", (), {"data": data})()

    out = tools._sector_median_pe(_FakeSB(), "IT")
    assert seen["ids"] == [1, 2, 3], "only tradable companies may be sector constituents"
    assert out["constituents_with_pe"] == 3

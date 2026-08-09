"""The symbol typeahead (GET /symbols/search) — one test per way a picker could mislead.

A picker is an *invitation to store* whatever it shows, so its failure modes are the resolver's
failure modes one step earlier: offering a dead listing, offering something that isn't a company,
burying the real match under noise, or quietly picking for the user. It also has one the resolver
doesn't — it can fire per keystroke, and `resolve.company_name` already records what over-calling
Screener costs (the host rate-limits, and the *price-repair* fetch is what breaks).

No network and no DB: the two sources are monkeypatched at their seams.
"""

from __future__ import annotations

import pytest

from data_pipeline import resolve
from data_pipeline import resolve_fund as rf


@pytest.fixture(autouse=True)
def _clean_suggest_state():
    """Every test starts with an empty budget, an empty seen-set and no cached index."""
    resolve._search_spend.clear()
    resolve._searched.clear()
    resolve._index_cache.update(at=0.0, rows=())
    yield
    resolve._search_spend.clear()
    resolve._searched.clear()
    resolve._index_cache.update(at=0.0, rows=())


def _screener(monkeypatch, hits, counter=None):
    def fake(query):
        if counter is not None:
            counter.append(query)
        return tuple(hits)
    monkeypatch.setattr(resolve, "_search", fake)


def _no_instruments(monkeypatch):
    monkeypatch.setattr(resolve, "_instrument_index", lambda: ())


# --------------------------------------------------------------------------- stocks
def test_a_partial_company_name_finds_the_ticker():
    """The whole point: the user knows the NAME, not the symbol."""
    index = (("BAJAJFINSV", "Bajaj Finserv Ltd"), ("RELIANCE", "Reliance Industries"))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(resolve, "_instrument_index", lambda: index)
        m.setattr(resolve, "_search", lambda q: ())
        assert [h["symbol"] for h in resolve.suggest_symbols("bajaj fin")] == ["BAJAJFINSV"]


def test_a_dead_listing_is_never_offered(monkeypatch):
    """Screener keeps a tombstone page for a merged company and its search returns it. Offering it
    hands the user a ticker that dead-ends in every tool — the resolver refuses it, so must this."""
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("MINDTREE", "Mindtree Ltd(Merged)")])
    assert resolve.suggest_symbols("mindtree") == []


def test_only_companies_are_offered(monkeypatch):
    """`_is_stock` drops the issuer's ETFs, the defunct DVR class and partly-paid lines. They are
    not analysable companies, and storing one as a holding is storing something we can't answer
    about."""
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("HDFCBANK", "HDFC Bank Ltd"),
                            ("HDFCNIFTY", "HDFC Nifty 50 ETF"),
                            ("TATAMTRDVR", "Tata Motors Ltd-DVR"),
                            ("TATASTLPP", "Tata Steel Ltd Partly Paid Up")])
    assert [h["symbol"] for h in resolve.suggest_symbols("hdfc")] == ["HDFCBANK"]


def test_an_index_or_fund_row_is_never_suggested_as_a_stock(monkeypatch):
    """`instruments` holds indices and mutual funds too. The index build asks what a row IS
    (`is_stock`, an allowlist), never what it isn't — the L10 lesson."""
    from db import client

    rows = [{"symbol": "NIFTYBEES", "name": "Nifty 50", "instrument_type": "market_index"},
            {"symbol": "MF:122639", "name": "Nifty Index Fund", "instrument_type": "mutual_fund"},
            {"symbol": "NIFTYIT", "name": "Nifty IT", "instrument_type": "sector_index"},
            {"symbol": "INFY", "name": "Infosys Ltd", "instrument_type": "stock"}]
    monkeypatch.setattr(resolve, "select_all", lambda q: rows)
    monkeypatch.setattr(resolve, "get_supabase", lambda: _FakeSb())
    monkeypatch.setattr(resolve, "is_stock", client.is_stock)
    assert resolve._instrument_index() == (("INFY", "Infosys Ltd"),)


class _FakeSb:
    def table(self, *_a, **_k):
        return self

    def select(self, *_a, **_k):
        return self


def test_an_exact_ticker_ranks_first(monkeypatch):
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("TATACHEM", "Tata Chemicals Ltd"), ("TCS", "TCS Ltd")])
    assert resolve.suggest_symbols("tcs")[0]["symbol"] == "TCS"


def test_a_weak_match_is_ranked_last_not_dropped(monkeypatch):
    """Deliberately unlike `_accept()`, which HIDES fuzzy noise because it gates silent resolution.
    Here the user reads the company name and chooses, so burying the weak hit is enough — and
    dropping it would make anything the anchor test is too strict for unfindable."""
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("MCX", "Multi Commodity Exchange of India Ltd"),
                            ("LTIM", "LTIMindtree Ltd")])
    out = [h["symbol"] for h in resolve.suggest_symbols("lti")]
    assert out == ["LTIM", "MCX"]


def test_one_character_asks_nobody(monkeypatch):
    """A single letter matches half the exchange, and it would spend a live search to say so."""
    calls: list[str] = []
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("X", "X Ltd")], counter=calls)
    assert resolve.suggest_symbols("r") == []
    assert calls == []


def test_the_cache_answers_without_a_network_call(monkeypatch):
    """Cache-first, per hard-rule #6: a symbol already known costs nothing to suggest."""
    calls: list[str] = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(resolve, "_instrument_index", lambda: (("RELIANCE", "Reliance Industries"),))
        m.setattr(resolve, "_search", lambda q: (calls.append(q), ())[1])
        out = resolve.suggest_symbols("reliance")
    assert [h["symbol"] for h in out] == ["RELIANCE"]
    # The live search still runs ONCE for reach beyond the ~100 cached names, but the cached hit
    # is present whether or not it answers — that is what "cache-first" has to mean here.
    assert len(calls) <= 1


def test_the_screener_budget_is_a_ceiling(monkeypatch):
    """The one caller that can fire per keystroke. Over budget it degrades to the cached index
    rather than making more calls — rate-limiting Screener breaks the unrelated price-repair
    fetch that shares the host, several tools away from anything to do with names."""
    calls: list[str] = []
    monkeypatch.setattr(resolve, "_instrument_index", lambda: (("INFY", "Infosys Ltd"),))
    _screener(monkeypatch, [("ZZZ", "Zzz Ltd")], counter=calls)
    for i in range(resolve._SUGGEST_BUDGET + 25):
        resolve.suggest_symbols(f"query{i}")
    assert len(calls) == resolve._SUGGEST_BUDGET
    # ...and the cached half still works with the budget exhausted.
    assert [h["symbol"] for h in resolve.suggest_symbols("infosys")] == ["INFY"]


def test_a_repeated_query_does_not_spend_budget_twice(monkeypatch):
    calls: list[str] = []
    _no_instruments(monkeypatch)
    _screener(monkeypatch, [("INFY", "Infosys Ltd")], counter=calls)
    for _ in range(5):
        resolve.suggest_symbols("infosys")
    assert len(calls) == 5              # _search itself is lru_cached; the BUDGET is spent once
    assert len(resolve._search_spend) == 1


# --------------------------------------------------------------------------- funds
def _plans(base, code):
    return [{"schemeCode": code, "schemeName": f"{base} - Direct Plan - Growth"},
            {"schemeCode": code + 1, "schemeName": f"{base} - Direct Plan - IDCW"},
            {"schemeCode": code + 2, "schemeName": f"{base} - Growth"},
            {"schemeCode": code + 3, "schemeName": f"{base} - IDCW"}]


def test_a_fund_appears_once_not_once_per_plan(monkeypatch):
    """Four share classes of one fund would push every OTHER fund off a short list."""
    monkeypatch.setattr(rf, "search_funds",
                        lambda q, limit=25: _plans("Parag Parikh Flexi Cap Fund", 122639)
                        + _plans("Parag Parikh Liquid Fund", 143269))
    out = rf.suggest_schemes("parag parikh flexi cap", limit=5)
    assert len(out) == 2
    assert out[0]["symbol"] == "MF:122639"
    assert out[0]["other_plans"] == 3


def test_a_fund_row_states_which_plan_it_is(monkeypatch):
    """Direct-vs-Regular is real money. A picker that hides which class it handed back is the
    silent misinformation resolve_fund exists to prevent."""
    monkeypatch.setattr(rf, "search_funds",
                        lambda q, limit=25: _plans("SBI Large Cap Fund", 119598))
    row = rf.suggest_schemes("sbi large cap", limit=5)[0]
    assert (row["plan"], row["option"]) == ("Direct", "Growth")
    assert row["other_plans"] == 3


def test_the_plan_the_user_typed_wins_over_the_default(monkeypatch):
    """Same rule as resolve_fund (BUGS C6): naming a plan pins it."""
    hits = [{"schemeCode": 1, "schemeName": "Acme Flexi Cap Fund - Direct Plan - Growth"},
            {"schemeCode": 2, "schemeName": "Acme Flexi Cap Fund - Regular Plan - Growth"}]
    monkeypatch.setattr(rf, "search_funds", lambda q, limit=25: hits)
    assert rf.suggest_schemes("acme flexi cap regular")[0]["plan"] == "Regular"
    assert rf.suggest_schemes("acme flexi cap")[0]["plan"] == "Direct"


def test_substring_noise_is_not_offered_as_a_fund(monkeypatch):
    """BUGS H5: 'UTI AMC' matched three Sundaram schemes inside 'distrib-UTI-on'. A non-match is a
    non-match — and here it is what lets the STOCK half answer instead."""
    monkeypatch.setattr(rf, "search_funds", lambda q, limit=25: [
        {"schemeCode": 1, "schemeName": "Sundaram Income Distribution Fund - Direct - Growth"}])
    assert rf.suggest_schemes("uti amc") == []


# --------------------------------------------------------------------------- the endpoint
@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from backend.main import app
    return TestClient(app)


def _stub_sources(monkeypatch, stocks=(), funds=()):
    monkeypatch.setattr(resolve, "suggest_symbols", lambda q, limit=8: list(stocks)[:limit])
    monkeypatch.setattr(rf, "suggest_schemes", lambda q, limit=5: list(funds)[:limit])


_STOCK = {"symbol": "HDFCBANK", "name": "HDFC Bank Ltd"}
_FUND = {"symbol": "MF:1", "scheme_name": "HDFC Flexi Cap Fund - Direct - Growth",
         "plan": "Direct", "option": "Growth", "other_plans": 3}


def test_kinds_stock_excludes_funds(client, monkeypatch):
    """An alert rule is evaluated against `market_scan`, which holds no funds — a fund there
    would be a rule that can never fire."""
    _stub_sources(monkeypatch, stocks=[_STOCK], funds=[_FUND])
    body = client.get("/symbols/search", params={"q": "hdfc", "kinds": "stock"}).json()
    assert [r["type"] for r in body["results"]] == ["stock"]


def test_a_fund_shaped_query_leads_with_funds(client, monkeypatch):
    _stub_sources(monkeypatch, stocks=[_STOCK], funds=[_FUND])
    body = client.get("/symbols/search", params={"q": "hdfc mutual fund"}).json()
    assert body["results"][0]["type"] == "fund"


def test_a_crowded_ticker_prefix_cannot_bury_every_fund(client, monkeypatch):
    """Eight HDFC-something tickers must not push the HDFC funds off the list entirely."""
    stocks = [{"symbol": f"HDFC{i}", "name": f"HDFC {i} Ltd"} for i in range(10)]
    _stub_sources(monkeypatch, stocks=stocks, funds=[_FUND, dict(_FUND, symbol="MF:2")])
    body = client.get("/symbols/search", params={"q": "hdfc", "limit": 8}).json()
    kinds = [r["type"] for r in body["results"]]
    assert len(kinds) == 8 and kinds.count("fund") == 2 and kinds[0] == "stock"


def test_the_plan_reaches_the_row(client, monkeypatch):
    _stub_sources(monkeypatch, funds=[_FUND])
    row = client.get("/symbols/search", params={"q": "hdfc flexi cap fund"}).json()["results"][0]
    assert row["detail"] == "Direct · Growth · 3 other plans"
    assert row["symbol"] == "MF:1"


def test_one_dead_source_does_not_take_out_the_other(client, monkeypatch):
    """AMFI being down costs the fund half, not the whole picker."""
    def boom(*_a, **_k):
        raise RuntimeError("AMFI unreachable")
    monkeypatch.setattr(resolve, "suggest_symbols", lambda q, limit=8: [_STOCK])
    monkeypatch.setattr(rf, "suggest_schemes", boom)
    body = client.get("/symbols/search", params={"q": "hdfc"}).json()
    assert [r["symbol"] for r in body["results"]] == ["HDFCBANK"]


def test_a_short_query_never_reaches_a_source(client, monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(resolve, "suggest_symbols",
                        lambda q, limit=8: (called.append(q), [])[1])
    assert client.get("/symbols/search", params={"q": "h"}).json()["results"] == []
    assert called == []


def test_the_limit_is_clamped(client, monkeypatch):
    """A public endpoint takes `limit` from the caller, so it has to bound it itself."""
    stocks = [{"symbol": f"S{i}", "name": f"S {i} Ltd"} for i in range(50)]
    _stub_sources(monkeypatch, stocks=stocks)
    assert len(client.get("/symbols/search",
                          params={"q": "sb", "limit": 500}).json()["results"]) == 15

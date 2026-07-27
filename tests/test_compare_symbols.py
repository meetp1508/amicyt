"""master-plan-v6 §2 — the batch comparison tool.

compare_symbols is a correctness fix dressed as a convenience: comparing three names used to mean
the model firing 3-9 single-symbol calls inside one iteration budget, which fails QUIETLY (runs out
of iterations having compared two of three, with nothing in the text admitting the third was
dropped). So the tests here are less about the happy path and more about the two ways it could give
a confidently-wrong answer:

  * resolving five names, silently dropping the ambiguous one, and comparing the four that resolved
    — the multi-symbol form of CLAUDE.md's worst outcome (answering about the wrong company);
  * returning rows with no `company_name`, the one field that catches a wrong-but-healthy ticker,
    because model._dispatch only stamps a top-level `symbol`.

Everything is monkeypatched at the orchestrator.tools boundary, so this suite touches no network,
no database and no model — it exercises the tool's CONTROL FLOW, which is the part that has to be
right regardless of what the fetchers return.
"""

from __future__ import annotations

import pytest

from orchestrator import intent, planner, tools


# --------------------------------------------------------------------------- fixtures
@pytest.fixture
def wired(monkeypatch):
    """Deterministic stand-ins for every external call compare_symbols makes.

    resolve_symbol upper-cases and de-spaces (real resolve_symbol's fallback behaviour); every
    fetcher returns a healthy, distinguishable payload; company_name is cache-only in real life so
    a dict lookup is faithful.
    """
    names = {"INFY": "Infosys Ltd", "TCS": "Tata Consultancy Services Ltd",
             "WIPRO": "Wipro Ltd", "HDFCBANK": "HDFC Bank Ltd"}
    # A faithful stand-in for resolve_symbol: names map to their canonical ticker (that is the
    # resolver's whole job — "Infosys" -> INFY), and an already-canonical ticker passes through.
    aliases = {"INFOSYS": "INFY", "TATA CONSULTANCY SERVICES": "TCS"}

    monkeypatch.setattr(tools, "resolve_symbol",
                        lambda s: aliases.get((s or "").upper().strip(),
                                              (s or "").upper().replace(" ", "")))
    monkeypatch.setattr(tools, "ambiguous_matches", lambda q: None)
    monkeypatch.setattr(tools, "retired_ticker", lambda s: None)
    monkeypatch.setattr(tools, "company_name", lambda s: names.get(s))

    def _fund(symbol):
        return {"symbol": symbol, "sector": "IT", "basis": "consolidated", "period": "Mar 2026",
                "pe_ratio": 25.0, "sector_median_pe": 26.1, "market_cap": 500000,
                "book_value": 300.0, "dividend_yield_pct": 1.5, "roe_pct": 28.0, "roce_pct": 35.0,
                "revenue": 150000, "net_profit": 30000}

    def _value(symbol):
        return {"symbol": symbol, "graham_number": 210.0, "vs_graham": "trading above",
                "passed": 3, "evaluated": 6, "score": "passes 3 of 6 evaluated criteria",
                "not_evaluated": [{"criterion": "current_ratio", "reason": "no split published"}]}

    def _momentum(symbol):
        return {"price": 1500.0, "as_of": "2026-07-22", "rsi_14": 55.0, "above_ma_50": True,
                "above_ma_200": True, "macd_state": "bullish", "return_1m_pct": 2.0,
                "return_3m_pct": 6.0, "return_1y_pct": 18.0}

    monkeypatch.setattr(tools, "get_fundamentals", _fund)
    monkeypatch.setattr(tools, "get_value_score", _value)
    monkeypatch.setattr(tools, "_momentum_row", _momentum)
    return names


# --------------------------------------------------------------------------- bounds
@pytest.mark.parametrize("bad", [[], ["INFY"], "INFY"])
def test_fewer_than_two_names_is_refused(bad, wired):
    out = tools.compare_symbols(bad)
    assert "error" in out and "at least 2" in out["error"]
    assert "comparison" not in out


def test_more_than_five_names_is_refused(wired):
    out = tools.compare_symbols(["A", "B", "C", "D", "E", "F"])
    assert "error" in out and "at most 5" in out["error"]
    assert "comparison" not in out


def test_a_string_of_names_is_accepted_not_just_a_list(wired):
    """Gemini sends 'INFY vs TCS' as often as ['INFY','TCS']; rejecting the string form would push
    it back to N single-symbol calls — the very thing this tool replaces."""
    for form in ("INFY vs TCS", "INFY, TCS", "INFY and TCS", "INFY/TCS"):
        out = tools.compare_symbols(form)
        assert out.get("symbols") == ["INFY", "TCS"], form


def test_duplicate_names_collapse_to_one_column(wired):
    """'Infosys' and 'INFY' are one company. Two columns would double-count it in any ranking."""
    out = tools.compare_symbols(["Infosys", "INFY", "TCS"])
    assert out["symbols"] == ["INFY", "TCS"]


# --------------------------------------------------------------------------- the two worst outcomes
def test_an_ambiguous_name_aborts_the_whole_call_and_fetches_nothing(monkeypatch, wired):
    """The headline guard. One ambiguous name must not yield a confident 4-way ranking that drops
    the 5th — that answers a question nobody asked."""
    fetched: list[str] = []
    monkeypatch.setattr(tools, "get_fundamentals",
                        lambda s: fetched.append(s) or {"symbol": s})
    monkeypatch.setattr(tools, "ambiguous_matches",
                        lambda q: [{"symbol": "VEDL"}, {"symbol": "VAML"}] if "VEDANTA" in q.upper()
                        else None)

    out = tools.compare_symbols(["INFY", "TCS", "Vedanta"])
    assert "error" in out and "comparison" not in out
    assert out["unresolved"][0]["query"] == "Vedanta"
    assert fetched == [], "nothing may be fetched once a name is known to be ambiguous"


def test_a_retired_ticker_also_aborts_the_call(monkeypatch, wired):
    monkeypatch.setattr(tools, "retired_ticker",
                        lambda s: {"reason": "demerged", "successors": ["TMPV", "TMCV"]}
                        if s == "TATAMOTORS" else None)
    out = tools.compare_symbols(["INFY", "TATAMOTORS"])
    assert "error" in out and "comparison" not in out
    assert any("TATAMOTORS" in u.get("symbol", "") for u in out["unresolved"])


def test_every_row_carries_company_name(wired):
    """The one field that catches a wrong-but-real ticker. _dispatch only stamps the TOP-LEVEL
    symbol, so a multi-symbol payload would carry none unless the tool stamps each row itself."""
    out = tools.compare_symbols(["INFY", "TCS", "WIPRO"])
    for row in out["comparison"]:
        assert row["company_name"] == wired[row["symbol"]]


# --------------------------------------------------------------------------- content
def test_all_four_aspects_are_present_by_default(wired):
    row = tools.compare_symbols(["INFY", "TCS"])["comparison"][0]
    assert set(row) >= {"valuation", "quality", "momentum", "value_screen"}
    assert row["valuation"]["pe_ratio"] == 25.0
    assert row["quality"]["roe_pct"] == 28.0
    assert row["value_screen"]["passed"] == 3
    assert row["momentum"]["macd_state"] == "bullish"


def test_aspects_can_be_narrowed(wired):
    out = tools.compare_symbols(["INFY", "TCS"], aspects=["valuation"])
    assert out["aspects"] == ["valuation"]
    row = out["comparison"][0]
    assert "valuation" in row and "momentum" not in row and "value_screen" not in row


def test_it_returns_no_band_and_no_ranking(wired):
    """FACTS ONLY. A band per name would be five ranked forward-looking claims — a recommendation
    however it's phrased, and get_prediction is the only tool allowed to look forward."""
    import json

    blob = json.dumps(tools.compare_symbols(["INFY", "TCS", "WIPRO"]))
    assert "confidence_band" not in blob and '"band"' not in blob
    assert "rank_score" not in blob and '"direction"' not in blob


def test_a_missing_fetch_is_reported_not_hidden(monkeypatch, wired):
    """A row that couldn't be valued must say so — a silent gap reads as 'zero' or 'bad'."""
    monkeypatch.setattr(tools, "get_fundamentals",
                        lambda s: {"symbol": s, "error": "no fundamentals"} if s == "TCS"
                        else {"symbol": s, "sector": "IT", "pe_ratio": 25.0, "roe_pct": 28.0})
    rows = {r["symbol"]: r for r in tools.compare_symbols(["INFY", "TCS"])["comparison"]}
    assert "fundamentals_error" in rows["TCS"]
    assert "valuation" not in rows["TCS"]
    assert "valuation" in rows["INFY"]


# --------------------------------------------------------------------------- wiring
def test_a_comparison_question_plans_the_batch_tool():
    the_plan = planner.plan("compare INFY and TCS")
    assert the_plan["question_type"] == "compare"
    assert [s["tool"] for s in the_plan["steps"]] == ["compare_symbols"]


def test_comparison_keeps_every_tool_exposed():
    """compare stays OUT of router.PRUNE_TYPES: a comparison usually needs a follow-up (a band on
    one name, its news), and a wrong prune is worse than no prune (router.py's own rule)."""
    from orchestrator import router

    route = router.route("compare INFY and TCS", planner.plan("compare INFY and TCS"))
    assert route["tools"] is None, "the full registry must stay available for the follow-up"


def test_compare_is_declared_and_registered():
    assert "compare_symbols" in tools.ACTIVE_REGISTRY
    assert any(d.name == "compare_symbols" for d in tools.ACTIVE_DECLARATIONS)
    assert "compare_symbols" not in tools.USER_SCOPED_TOOLS


def test_the_trace_records_all_compared_symbols(monkeypatch, wired):
    """titles.make_title reads trace['symbols']; a comparison must contribute ALL its names so the
    chat titles 'INFY vs TCS', not just the first. This is model._dispatch's multi-symbol path."""
    from orchestrator.model import _dispatch

    trace = {"tool_timings": [], "symbols": []}
    _dispatch("compare_symbols", {"symbols": ["INFY", "TCS", "WIPRO"]}, trace)
    assert trace["symbols"] == ["INFY", "TCS", "WIPRO"]


def test_the_title_names_both_companies(wired):
    from orchestrator import titles

    title = titles.make_title("compare INFY and TCS", tools_called=["compare_symbols"],
                              answer="Here is the comparison.", symbols=["INFY", "TCS"])
    assert "INFY" in title and "TCS" in title


def test_compare_classifies_back_to_a_compare_intent(wired):
    """The tool the model chose is a strong post-hoc signal (intent._TOOL_TYPE)."""
    assert intent.extract_intent("put these side by side",
                                 ["compare_symbols"])["question_type"] == "compare"


# ------------------------------------------------------ separator parsing (BUGS M8)
@pytest.mark.parametrize("typed,expected", [
    # "and" is the one separator that also lives INSIDE Indian company names.
    ("Larsen and Toubro vs Infosys", ["Larsen and Toubro", "Infosys"]),
    ("Procter and Gamble vs HUL", ["Procter and Gamble", "HUL"]),
    ("Larsen and Toubro, Infosys", ["Larsen and Toubro", "Infosys"]),
    # ...but it must still work when it really IS the separator.
    ("INFY and TCS", ["INFY", "TCS"]),
    # the unambiguous ones are untouched
    ("INFY, TCS", ["INFY", "TCS"]),
    ("INFY vs TCS", ["INFY", "TCS"]),
    ("INFY versus TCS", ["INFY", "TCS"]),
    ("INFY/TCS", ["INFY", "TCS"]),
])
def test_a_conjunction_in_a_company_name_is_not_a_separator(typed, expected):
    """Splitting on "and" unconditionally turned "Procter and Gamble vs HUL" into THREE names, so
    the comparison table grew a column for a company nobody asked about (or tripped the 5-name
    refusal on a two-name request)."""
    assert tools._coerce_symbol_list(typed) == expected

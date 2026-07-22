"""Regression tests for the ops/UI findings (BUGS.md C5, H3, L1, L5, L6, L7, L9)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"^\s*//.*$", "", src, flags=re.M)


def _strip_py_comments(src: str) -> str:
    src = re.sub(r'"""(.*?)"""', "", src, flags=re.S)
    return re.sub(r"^\s*#.*$", "", src, flags=re.M)


# Comments are stripped: these tests assert on what the code DOES. A comment that names the thing
# it removed ("this used to render 24,891.40") is documentation worth keeping, not a violation.
APP_JS_RAW = (ROOT / "frontend" / "web" / "app.js").read_text()
APP_JS = _strip_js_comments(APP_JS_RAW)
STREAMLIT = _strip_py_comments((ROOT / "frontend" / "app.py").read_text())
WORKFLOW = (ROOT / ".github" / "workflows" / "daily_pipeline.yml").read_text()


# --------------------------------------------------------------------------- C5
def test_no_hardcoded_index_values_in_the_frontend():
    """BUGS.md C5 — the header used to paint invented NIFTY/SENSEX quotes when /ticker failed.

    The product's entire premise is that every number on screen is real and checkable. A
    placeholder styled exactly like a live quote is indistinguishable from one.
    """
    assert "FALLBACK_TICKER" not in APP_JS

    # No number that looks like an index level (e.g. 24,891.40 / 81,742.10) may be literal.
    literals = re.findall(r"'\d{2},\d{3}\.\d{2}'", APP_JS)
    assert not literals, f"hardcoded index-like values still present: {literals}"

    for ghost in ("24,891.40", "81,742.10", "51,983.65"):
        assert ghost not in APP_JS


def test_the_ticker_says_so_when_it_has_no_data():
    assert "Live index data unavailable" in APP_JS


# --------------------------------------------------------------------------- C4 (UI half)
def test_every_tool_has_a_human_label_in_the_progress_checklist():
    """An unlabelled tool renders as a raw function name in the live checklist."""
    from orchestrator.tools import ACTIVE_REGISTRY

    labels = re.search(r"const TOOL_LABELS = \{(.*?)\};", APP_JS, re.S).group(1)
    for tool in ACTIVE_REGISTRY:
        assert f"{tool}:" in labels, f"{tool} has no human label in app.js"


# --------------------------------------------------------------------------- H3
def test_the_daily_cron_has_the_key_the_portfolio_monitor_needs():
    """Without SUPABASE_SERVICE_KEY the monitor raised every night and the alerts feature was dead."""
    assert "SUPABASE_SERVICE_KEY" in WORKFLOW


def test_a_configured_stage_that_crashes_is_loud():
    """'skipped' and 'crashed' used to print the same line, which is how H3 hid for so long."""
    from data_pipeline import run_daily

    with pytest.raises(RuntimeError):
        run_daily._stage("boom", lambda: (_ for _ in ()).throw(RuntimeError("kaboom")))


def test_an_unconfigured_stage_is_skipped_quietly(monkeypatch, capsys):
    from data_pipeline import run_daily

    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    ran = []
    run_daily._stage("monitor", lambda: ran.append(1), requires="SUPABASE_SERVICE_KEY")
    assert ran == []
    assert "skipped" in capsys.readouterr().out


# --------------------------------------------------------------------------- L1
def test_multi_agent_rate_limits_are_handled(monkeypatch):
    """The MULTI_AGENT branch used to return BEFORE the try/except, so a 429 escaped as a 500."""
    from google.genai import errors as genai_errors

    from orchestrator import model

    monkeypatch.setenv("MULTI_AGENT", "1")

    class _Err(genai_errors.ClientError):
        def __init__(self):
            self.code = 429
            self.message = "quota"

    import orchestrator.multi_agent as ma
    monkeypatch.setattr(ma, "run", lambda *a, **k: (_ for _ in ()).throw(_Err()))

    out = model.ask_traced("hi there")            # must NOT raise
    assert "free-tier daily limit" in out["answer"]


# --------------------------------------------------------------------------- L5
def test_screener_page_is_fetched_once_per_symbol_per_day(monkeypatch):
    """repair_close + cross_check_close + get_fundamentals each hit the same page independently."""
    from data_pipeline import screener

    calls = []
    monkeypatch.setattr(screener, "_get", lambda url: (calls.append(url), ("View Standalone", None))[1])
    screener._page_cache.clear()

    screener.fetch_company("INFY")
    screener.fetch_company("INFY")
    screener.fetch_company("INFY")
    assert len(calls) == 1, f"page refetched {len(calls)}x for the same symbol"

    screener.fetch_company("TCS")
    assert len(calls) == 2, "a different symbol must still be fetched"


# --------------------------------------------------------------------------- L6
def test_a_failed_turn_does_not_leave_a_dangling_user_message():
    catch = re.search(r"\} catch \(e\) \{(.*?)\n    \} finally \{", APP_JS, re.S).group(1)
    assert "history.pop()" in catch


# --------------------------------------------------------------------------- L7
def test_the_streamlit_fallback_has_no_mock_ui():
    """CLAUDE.md: the UI surfaces only real features. The fallback kept advertising dead pages."""
    for fiction in ("Watchlist", "Learn", "Free plan"):
        assert fiction not in STREAMLIT, f"mock UI element still present: {fiction}"


def test_the_streamlit_fallback_personalises_answers():
    assert "build_memory_block" in STREAMLIT
    assert "user_memory=memory" in STREAMLIT


# --------------------------------------------------------------------------- L8
def test_the_gemini_default_agrees_across_code_and_docs():
    from orchestrator.model import MODEL_NAME  # noqa: F401  (import proves it loads)
    import orchestrator.model as m

    default = re.search(r'GEMINI_MODEL", "([^"]+)"', Path(m.__file__).read_text()).group(1)
    example = re.search(r"^GEMINI_MODEL=(.+)$",
                        (ROOT / ".env.example").read_text(), re.M).group(1).strip()
    assert default == example, f"code default {default!r} != .env.example {example!r}"


# --------------------------------------------------------------------------- L9
def test_fundamentals_period_is_stable_when_the_pl_table_fails_to_parse():
    """`period` is half the unique key, so a today's-date fallback inserted a NEW row every fetch."""
    from data_pipeline.ingest_fundamentals import UNKNOWN_PERIOD

    assert UNKNOWN_PERIOD == "unknown"
    assert not re.match(r"\d{4}-\d{2}-\d{2}", UNKNOWN_PERIOD)


def test_an_unknown_period_is_reported_as_null_not_as_a_date():
    import orchestrator.tools as t

    src = Path(t.__file__).read_text()
    assert 'None if r["period"] == "unknown" else r["period"]' in src

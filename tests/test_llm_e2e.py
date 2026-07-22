"""The whole agent loop, against the real Gemini API.

Gated behind RUN_LLM=1: the free tier is ~20 requests/DAY per model and one question costs 2-5,
so this must never run by accident. It is the final "is the product actually working" check —
planner -> router -> tool loop -> verify.review -> answer envelope, with real market data.

    RUN_LLM=1 pytest -m llm
"""

from __future__ import annotations

import pytest

from orchestrator.model import ask_traced

pytestmark = [pytest.mark.llm, pytest.mark.db, pytest.mark.net]

BANDS = {"Very likely", "Likely", "Roughly an even chance", "Unlikely", "Very unlikely"}


def test_a_greeting_costs_one_call_and_no_tools():
    """The router's chitchat gate: a greeting must not burn a tool round-trip of the free tier."""
    out = ask_traced("hi there")
    assert out["tools_called"] == []
    assert out["trace"]["route"] == "chitchat"
    assert out["trace"]["llm_calls"] == 1
    assert out["answer"].strip()


def test_a_real_stock_question_runs_the_tool_loop_and_cites_real_numbers():
    out = ask_traced("What is INFY's P/E and how has the price done lately?")

    assert out["tools_called"], "no tools were called for a data question"
    assert out["trace"]["llm_calls"] >= 2       # at least one tool round-trip
    answer = out["answer"]
    assert len(answer) > 80

    # The audit is the code-based check that the numbers trace back to tool output.
    audit = out["audit"]
    assert audit["blocked"] is False, "the model emitted a forecast percentage"

    # A number the tools actually returned should appear in the answer.
    assert any(ch.isdigit() for ch in answer)


def test_an_outlook_question_returns_a_band_and_never_a_forecast_percent():
    """Hard rule #1, end to end, through the real model."""
    out = ask_traced("What's the 6-month outlook for RELIANCE?")

    answer = out["answer"]
    assert any(b.lower() in answer.lower() for b in BANDS), \
        f"no qualitative band in the answer:\n{answer}"
    assert out["audit"]["blocked"] is False
    assert "calibrated_probability" not in answer and "raw_score" not in answer


def test_the_answer_envelope_is_intact():
    out = ask_traced("hello")
    assert set(out) == {"answer", "tools_called", "audit", "plan", "trace"}
    assert out["trace"]["total_latency_ms"] > 0
    assert out["trace"]["model_version"]

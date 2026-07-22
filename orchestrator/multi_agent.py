"""Multi-agent orchestration — the Phase-2 "multi-agent collaboration" pattern.

A **Quant agent** (price/prediction/scan tools) and a **Fundamental agent** (fundamentals/news
tools) each run the existing tool-loop over a NAME-FILTERED subset of the shared tool registry,
producing a tight specialist brief. A **Synthesizer** then merges the two briefs into the final
analyst answer under the normal system prompt + hard rules, and the whole thing still passes
through the code-based reflection audit (verify.review).

COST: this makes ~3 LLM calls per question (×2–3 vs. the single loop), so it is **gated behind
MULTI_AGENT=1** in orchestrator/model.py and stays OFF on the free tier — the single-loop path is
unchanged by default. Enable it once billing is on (same pattern as the Phase-1 PLANNER_LLM gate).

Reuses model.py internals (_client/_generate/_dispatch/_history_to_contents/SYSTEM_PROMPT) and the
tool registry so a sub-agent is just the same loop with fewer tools — a refactor, not a rewrite.
"""

from __future__ import annotations

import time

from google.genai import types

from . import verify
from .model import (
    MAX_TOOL_ITERATIONS, SYSTEM_PROMPT, _client, _dispatch, _generate,
    _history_to_contents, _new_trace,
)
from .tools import ACTIVE_DECLARATIONS, ACTIVE_REGISTRY

QUANT_TOOLS = ("get_price_history", "get_prediction", "scan_market")
FUND_TOOLS = ("get_fundamentals", "search_news")

_QUANT_ROLE = (
    "You are a QUANTITATIVE / technical analyst on a research desk. Using ONLY your tools "
    "(price history, the prediction band, the market scan), write a TIGHT brief on the technical "
    "setup: trend vs the 50- & 200-day MAs, RSI, MACD state, momentum/returns, distance from the "
    "52-week high/low, and the get_prediction band for the relevant horizon. Cite the real "
    "numbers. Use the qualitative BAND for the forecast, never a percentage. Output a compact "
    "brief (bullets are fine) for a colleague to synthesise — not a full user-facing answer.")

_FUND_ROLE = (
    "You are a FUNDAMENTAL / news analyst on a research desk. Using ONLY your tools "
    "(fundamentals, news), write a TIGHT brief: valuation (P/E vs its history & sector — flag very "
    "high/negative), ROE & ROCE, revenue & net-profit trend, dividend yield, each with a one-clause "
    "read, plus 1–3 real recent headlines with source + date. Cite real numbers only; never quote "
    "a figure a tool didn't return. Output a compact brief for a colleague to synthesise.")

_SYNTH_NOTE = (
    "\n\n## Multi-agent synthesis mode\n"
    "Two specialist analysts have ALREADY gathered the data below. You have NO tools this turn — "
    "do not attempt to call any. Synthesise their briefs into your normal, well-structured analyst "
    "answer following all the rules above. Use ONLY numbers that appear in the briefs; if something "
    "is missing, say so rather than inventing it.")


def _run_agent(role: str, tool_names: tuple[str, ...], user_input: str,
               history: list[dict] | None, trace: dict | None = None,
               user_id: str | None = None) -> dict:
    """Run one specialist sub-agent over a tool SUBSET; return {text, tools_called, tool_results}.

    `trace` (A1) is SHARED across both sub-agents and the synthesizer, so the turn's totals show
    the true ~3x cost of multi-agent mode. `user_id` is passed through to _dispatch for the
    user-scoped tools, so identity binding behaves identically on this path.
    """
    names = set(tool_names)
    decls = [d for d in ACTIVE_DECLARATIONS if d.name in names]
    registry = {k: v for k, v in ACTIVE_REGISTRY.items() if k in names}
    config = types.GenerateContentConfig(
        system_instruction=role,
        tools=[types.Tool(function_declarations=decls)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    contents = _history_to_contents(history)
    contents.append(types.Content(role="user", parts=[types.Part(text=user_input)]))
    tools_called: list[str] = []
    tool_results: list = []

    for _ in range(MAX_TOOL_ITERATIONS):
        resp = _generate(_client(), contents, config, trace)
        calls = resp.function_calls or []
        if not calls:
            return {"text": (resp.text or "").strip(),
                    "tools_called": tools_called, "tool_results": tool_results}
        contents.append(resp.candidates[0].content)
        for call in calls:
            if call.name in registry:                # enforce the subset even if the model strays
                tools_called.append(call.name)
                result = _dispatch(call.name, dict(call.args or {}), trace, user_id)
                tool_results.append(result)
            else:
                result = {"error": f"{call.name} is not available to this agent"}
            contents.append(types.Content(
                role="user",
                parts=[types.Part.from_function_response(
                    name=call.name, response={"result": result})]))
    return {"text": "", "tools_called": tools_called, "tool_results": tool_results}


def run(user_input: str, history: list[dict] | None = None,
        user_memory: str | None = None, user_id: str | None = None) -> dict:
    """Quant + Fundamental briefs → Synthesizer. Mirrors ask_traced's return shape (incl. trace)."""
    started = time.perf_counter()
    trace = _new_trace()
    trace["route"] = "multi_agent"   # the router is bypassed: each sub-agent owns its tool subset
    trace["exposed_tools"] = sorted(set(QUANT_TOOLS) | set(FUND_TOOLS))

    mem = f"\n\n{user_memory}" if user_memory else ""
    quant = _run_agent(_QUANT_ROLE + mem, QUANT_TOOLS, user_input, history, trace, user_id)
    fund = _run_agent(_FUND_ROLE + mem, FUND_TOOLS, user_input, history, trace, user_id)

    briefs = (f"QUANTITATIVE / TECHNICAL BRIEF:\n{quant['text'] or '(no technical data)'}\n\n"
              f"FUNDAMENTAL / NEWS BRIEF:\n{fund['text'] or '(no fundamental data)'}")
    synth_config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT + mem + _SYNTH_NOTE)
    contents = _history_to_contents(history)
    contents.append(types.Content(role="user", parts=[types.Part(
        text=f"{user_input}\n\n---\n{briefs}")]))
    resp = _generate(_client(), contents, synth_config, trace)
    answer = (resp.text or "").strip()

    tools_called = quant["tools_called"] + fund["tools_called"]
    tool_results = quant["tool_results"] + fund["tool_results"]
    corrected, audit = verify.review(answer, tool_results, user_input, history)
    plan = [{"tool": "quant-agent", "why": "technical setup"},
            {"tool": "fundamental-agent", "why": "valuation & news"},
            {"tool": "synthesizer", "why": "merge into final view"}]
    trace["total_latency_ms"] = round((time.perf_counter() - started) * 1000)
    return {"answer": corrected, "tools_called": tools_called, "audit": audit, "plan": plan,
            "trace": trace}

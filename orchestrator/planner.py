"""Explicit planner pass — the Phase-1 "Planning" pattern.

Before the ReAct loop runs, we sketch WHICH tools to use and in what order, then hand that to
the model as a soft hint (it may follow or override) and surface it to the user as an
inspectable "Planned:" trace. This makes the agent's reasoning visible and teaches the
plan-then-act pattern.

Two modes:
  • heuristic (default, ZERO LLM calls) — reuse the Phase-0 intent classifier
    (orchestrator/intent.py) to map question_type → an ordered tool list. Free-tier-safe.
  • llm (gated behind PLANNER_LLM=1) — one JSON planning call to Gemini. Implemented but INERT
    until billing is on, so nothing extra is spent on the free tier.

Best-effort throughout: any hiccup degrades to an empty plan (the loop still works fine).
"""

from __future__ import annotations

import os

from . import intent

# question_type (from intent.extract_intent) → ordered tools, each with a short "why".
# Tool names must match orchestrator/tools.ACTIVE_REGISTRY.
_PLANS: dict[str, list[tuple[str, str]]] = {
    # "what's X trading at?" wants the LIVE price, which is get_quote's whole job — get_price_history
    # returns settled daily candles. Both are exposed: the quote answers "right now", the history
    # gives the day-change / 52w context an answer usually cites alongside it.
    "price": [
        ("get_quote", "the price right now, with the timestamp it belongs to"),
        ("get_price_history", "recent candles for change/52w context")],
    "news": [
        ("search_news", "pull recent headlines")],
    # value-investing.md Tier 1. Gemini can request several tools in ONE response (model.py's loop
    # dispatches them all in a single round trip), so the extra step costs a cached DB read, not
    # another LLM call against the ~20/day quota.
    "valuation": [
        ("get_fundamentals", "check P/E, ROE/ROCE, growth"),
        ("get_value_score", "score it against Graham's defensive criteria"),
        ("get_price_history", "read price for context")],
    "outlook": [
        ("get_price_history", "read price & technicals"),
        ("get_prediction", "get the directional band"),
        ("search_news", "scan for catalysts")],
    "discovery": [
        ("scan_market", "screen the market for the shortlist")],
    # v4 Feature 1. Not in router.PRUNE_TYPES on purpose: "how's my portfolio, should I sell
    # anything?" needs to reach the per-stock tools after reading the book, so all tools stay
    # exposed and this is only the suggested FIRST step.
    "portfolio": [
        ("get_portfolio_overview", "read the whole book: P&L, sector exposure, concentration")],
    # master-plan-v6 §2: one batch call, not N single-symbol round-trips. compare_symbols pulls
    # valuation, quality, momentum and the value-screen for every name at once from the same
    # cache-first fetchers — so a 3-way compare resolves in one tool call instead of 3-9.
    "compare": [
        ("compare_symbols", "all named companies side by side in one call")],
    # master-plan-v6 §1. One tool, no arguments, no network — and nothing else belongs here: a
    # question about our accuracy must be answered from the measured numbers, not from a stock.
    "methodology": [
        ("get_methodology", "the real measured accuracy, limits and rejected inputs")],
    # master-plan-v6 §4: a mutual-fund question. One batched fund tool; other tools stay exposed
    # (not pruned) so "compare this fund with that stock" can still reach them.
    "fund": [
        ("get_fund_overview", "NAV, category, CAGRs and the fund screen")],
    # BUGS M14: a request for fund IDEAS ("which fund should I invest in?", "top 5 funds"). Not
    # pruned — all tools stay exposed so a follow-up ("compare the top two", "how's my book?") is
    # still reachable — this is only the suggested FIRST step.
    "fund_suggest": [
        ("suggest_funds", "real, established funds in the fitting category — facts, not a buy list")],
    # A full analysis, a debate, or an unclassified question: use everything.
    "analysis": [
        ("get_fundamentals", "valuation & quality"),
        ("get_value_score", "margin of safety vs Graham's criteria"),
        ("get_price_history", "price & technicals"),
        ("get_prediction", "directional band"),
        ("search_news", "recent headlines")],
}
# debate and other fall back to the full analysis plan.
_FULL = _PLANS["analysis"]


def _heuristic_steps(user_input: str) -> tuple[str, list[dict]]:
    """Classify the question, then map it to an ordered [{tool, why}] plan (0 LLM calls).

    Returns (question_type, steps). The type is handed back too because router.py reuses it to
    decide which tools to EXPOSE — no need to classify the same question twice.
    """
    qtype = intent.extract_intent(user_input, [])["question_type"]
    steps = _PLANS.get(qtype, _FULL)
    return qtype, [{"tool": t, "why": why} for t, why in steps]


def _llm_steps(user_input: str, history: list[dict] | None) -> list[dict] | None:
    """LLM planner — one JSON call. Gated behind PLANNER_LLM; returns None if unavailable.

    Kept minimal and lazy-imported so the free-tier path never touches Gemini. Enable by
    setting PLANNER_LLM=1 once billing is on.

    NOTE (A1 observability): this calls generate_content directly rather than model._generate, so
    its tokens are NOT counted on the turn's trace. Harmless while inert on the free tier; route it
    through _generate(…, trace) if PLANNER_LLM is ever switched on for real.
    """
    try:  # pragma: no cover - inert on free tier
        import json

        from .model import _client, MODEL_NAME  # lazy: avoid import cycle at module load
        from google.genai import types

        tools = "get_price_history, get_prediction, search_news, get_fundamentals, scan_market"
        prompt = (
            "You are planning which tools to call to answer an Indian-stock question. "
            f"Available tools: {tools}. Return ONLY a JSON array of "
            '{"tool": <name>, "why": <short reason>} in call order. Question: ' + user_input)
        resp = _client().models.generate_content(
            model=MODEL_NAME, contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        data = json.loads(resp.text)
        steps = [{"tool": d["tool"], "why": d.get("why", "")}
                 for d in data if d.get("tool")]
        return steps or None
    except Exception:
        return None


def format_hint(steps: list[dict]) -> str:
    """One-line prompt hint describing the intended tool order (empty if no steps)."""
    if not steps:
        return ""
    order = " → ".join(s["tool"] for s in steps)
    return ("Suggested approach for this query (use your judgment — skip or add tools as the "
            f"data warrants): {order}.")


def plan(user_input: str, history: list[dict] | None = None) -> dict:
    """Return {"mode", "question_type", "steps": [{tool, why}], "hint"}. Never raises.

    `question_type` is the heuristic classification behind the plan; orchestrator/router.py
    consumes it to decide which tools to expose (see agentic-roadmap-v2.md item D1).
    """
    try:
        mode = "heuristic"
        steps: list[dict] | None = None
        # Classify even when the LLM planner runs — the router needs the type either way, and
        # it costs nothing (pure regex).
        qtype, heuristic_steps = _heuristic_steps(user_input)
        if os.environ.get("PLANNER_LLM"):
            steps = _llm_steps(user_input, history)
            mode = "llm" if steps else "heuristic"
        if steps is None:
            steps = heuristic_steps
        return {"mode": mode, "question_type": qtype, "steps": steps, "hint": format_hint(steps)}
    except Exception:
        return {"mode": "heuristic", "question_type": "other", "steps": [], "hint": ""}

"""Heuristic intent extraction — the Phase-0 "Goal-aware" pattern (Loop 1), ZERO LLM calls.

Populates the long-empty `interaction_log.extracted_intent` column so every interaction is
classified for the weekly, human-reviewed Loop-1 review (see CLAUDE.md → "Two improvement
loops"). Pure code, no API cost: `question_type` leans on the tools the model ACTUALLY called
(a strong, post-hoc signal) refined by keywords; tone/horizon/cost-basis come from the text.
Best-effort — never raises, so logging can't break a user's answer.
"""

from __future__ import annotations

import re

# Which tool implies which question type (strongest signal — the model already chose these).
_TOOL_TYPE = {
    "scan_market": "discovery",
    "get_sector_overview": "discovery",
    "get_fundamentals": "valuation",
    "get_value_score": "valuation",
    "get_prediction": "outlook",
    "get_quote": "price",
    "get_price_history": "price",
    "search_news": "news",
    "get_portfolio_overview": "portfolio",
}

_ANXIOUS_RE = re.compile(
    r"\b(worried|worry|nervous|anxious|scared|afraid|panic|stress|losing money|crash(?:ing)?|"
    r"should i (?:sell|exit|get out)|down a lot|stuck)\b", re.IGNORECASE)

_LONG_RE = re.compile(
    r"\b(long[\s-]?term|retire(?:ment)?|5\s?years?|10\s?years?|decades?|sip|buy and hold)\b",
    re.IGNORECASE)
_SHORT_RE = re.compile(
    r"\b(this week|today|tomorrow|intraday|short[\s-]?term|swing|next few days|quick)\b",
    re.IGNORECASE)
_MEDIUM_RE = re.compile(r"\b(6\s?months?|few months|medium[\s-]?term|this year)\b", re.IGNORECASE)

# "50 shares at ₹174", "bought 100 @ 250.5", "I hold 20 shares average price 189"
_COST_BASIS_RE = re.compile(
    r"(\d[\d,]*)\s*(?:shares?|units?|qty)?\b[^.\n]{0,25}?"
    r"(?:at|@|average(?:\s+(?:buy\s+)?price)?(?:\s+of)?|avg)\s*₹?\s*(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE)

_COMPARE_RE = re.compile(r"\b(compare|vs\.?|versus|better|which (?:is|one)|between)\b", re.IGNORECASE)

# A question about the user's holdings AS A WHOLE (v4 Feature 1 → get_portfolio_overview), as
# opposed to "I own 50 shares of X" — that's a single-stock question and stays with the per-stock
# tools. The give-away is the collective noun ("my portfolio/holdings") or a whole-book property
# (diversification, concentration, overall P&L) that no per-stock tool can answer.
_PORTFOLIO_RE = re.compile(
    r"\b(my (?:portfolio|holdings|investments|positions|stocks)"
    r"|portfolio (?:overview|health|risk|allocation|breakdown)"
    r"|how (?:well )?diversified|diversification"
    r"|am i (?:too |over)?(?:concentrated|diversified|exposed|overexposed)"
    r"|overall (?:p&l|pnl|profit|loss|returns?|performance))\b", re.IGNORECASE)

# Explicit request for a two-sided debate (the Phase-1 Bull/Bear/Moderator trigger).
_DEBATE_RE = re.compile(
    r"\b(bull (?:vs\.?|versus|and|/) *bear|bear (?:vs\.?|versus|and|/) *bull|"
    r"both sides|debate|case for and against|for and against|pros and cons|"
    r"bull case|bear case|steel[\s-]?man)\b", re.IGNORECASE)


def _question_type(user_input: str, tools_called: list[str]) -> str:
    """Classify the question, preferring the tools the model actually used."""
    text = user_input or ""
    if _DEBATE_RE.search(text):
        return "debate"            # explicit two-sided request — checked before everything else
    if _PORTFOLIO_RE.search(text):
        return "portfolio"         # before `compare`: "which of my holdings is weakest?" is both
    used = [t for t in tools_called if t in _TOOL_TYPE]
    if _COMPARE_RE.search(text):
        return "compare"
    distinct = {_TOOL_TYPE[t] for t in used}
    if len(distinct) >= 2:
        return "analysis"          # multi-tool = a full analysis
    if len(distinct) == 1:
        return next(iter(distinct))
    # No tools ran (clarifying question, greeting, or unresolved) — fall back to keywords.
    text = (user_input or "").lower()
    if re.search(r"(which stocks|what looks? (strong|weak|good)|top (movers|gainers|losers|picks)"
                 r"|best (momentum|stocks|setups|picks)|worth watching|screen|scanner?|breakout"
                 r"|move (up|down) (this|next)|strong (right )?now)", text):
        return "discovery"        # market-wide screen (no single company named) → scan_market
    if re.search(r"\b(price|quote|trading at|ltp)\b", text):
        return "price"
    if re.search(r"\b(news|headline|update)\b", text):
        return "news"
    # Value words earn 'valuation' too — "is INFY cheap?" used to fall through to 'other'. Kept to
    # UNAMBIGUOUS value language: "worth buying" and friends are really full-analysis questions, and
    # routing them here would prune away get_prediction and search_news (router.PRUNE_TYPES) — a
    # wrong prune is worse than no prune.
    if re.search(r"\b(pe|p/e|valuation|roe|roce|revenue|profit|fundamental"
                 r"|cheap|expensive|under ?valued|over ?valued|fair value|intrinsic value"
                 r"|margin of safety|graham|value (?:buy|stock|pick))\b", text):
        return "valuation"
    if re.search(r"\b(forecast|outlook|will it|prediction|target|rise|fall|go up|go down)\b", text):
        return "outlook"
    return "other"


def _symbols(user_input: str) -> list[str]:
    """Cheap uppercase-ticker guesses (2-12 A-Z/digit tokens); best-effort, may be empty."""
    return list(dict.fromkeys(re.findall(r"\b[A-Z][A-Z0-9]{1,11}\b", user_input or "")))[:5]


def extract_intent(user_input: str, tools_called: list[str] | None = None) -> dict:
    """Return a compact intent dict for interaction_log. Never raises."""
    try:
        tools_called = tools_called or []
        text = user_input or ""

        horizon = None
        if _SHORT_RE.search(text):
            horizon = "short"
        elif _LONG_RE.search(text):
            horizon = "long"
        elif _MEDIUM_RE.search(text):
            horizon = "medium"

        cost_basis = None
        m = _COST_BASIS_RE.search(text)
        if m:
            try:
                cost_basis = {"quantity": float(m.group(1).replace(",", "")),
                              "price": float(m.group(2).replace(",", ""))}
            except ValueError:
                cost_basis = None

        return {
            "question_type": _question_type(text, tools_called),
            "symbols": _symbols(text),
            "tone": "anxious" if _ANXIOUS_RE.search(text) else "neutral",
            "horizon": horizon,
            "cost_basis": cost_basis,
        }
    except Exception:
        return {"question_type": "other", "symbols": [], "tone": "neutral",
                "horizon": None, "cost_basis": None}

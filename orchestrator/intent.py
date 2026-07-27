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
    "get_methodology": "methodology",
    "compare_symbols": "compare",
    "get_fund_overview": "fund",
    "suggest_funds": "fund_suggest",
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

# A question about a MUTUAL FUND rather than a stock (v6 §4 → get_fund_overview). Strong fund
# vocabulary: an explicit "mutual fund"/"NAV"/"SIP"/"ELSS"/"AMC", or a fund-name shape ("<name>
# fund"), or a fund-category phrase. Kept off single ambiguous words: a bare "fund" alone is weak,
# so it must sit next to "mutual"/"index"/"debt"/"liquid" or a "... fund" ending.
_FUND_RE = re.compile(
    r"\b(mutual\s+fund|\bnav\b|\bsip\b|\belss\b|\bamc\b|index\s+fund|debt\s+fund|liquid\s+fund"
    r"|flexi\s*cap\s+fund|large\s*cap\s+fund|mid\s*cap\s+fund|small\s*cap\s+fund"
    r"|\w+\s+fund\b(?!\s*(?:manager|house|raising))|scheme)\b", re.IGNORECASE)

# A request to SUGGEST funds (BUGS M14 → suggest_funds), as opposed to asking about one named fund.
# It needs BOTH halves — fund context AND a suggestion verb — for the same reason _METHODOLOGY_RE
# does: either alone is a false-positive machine. "how is the X fund doing?" has fund context but no
# ask-for-ideas; "suggest a good stock" has the verb but no fund context. Only "suggest a flexi cap
# fund" / "top 5 mutual funds" has both. `\bfunds?\b` is safe next to "fundamentals" (no word
# boundary after 'fund' there). Checked BEFORE the plain fund type so a suggestion routes to the
# discovery tool, not the single-lookup one.
_FUND_CONTEXT_RE = re.compile(
    r"\b(mutual\s+funds?|\bfunds?\b|\bsip\b|\belss\b|\bscheme\b|index\s+fund|flexi\s*cap"
    r"|large\s*cap|mid\s*cap|small\s*cap|debt\s+fund|liquid\s+fund|balanced\s+advantage)\b",
    re.IGNORECASE)
_FUND_SUGGEST_VERB_RE = re.compile(
    r"\b(suggest\w*|recommend\w*|top\s+\d+|best|good\s+(?:fund|option|pick|choice)"
    r"|which\s+\w*\s*(?:fund|scheme|one|ones)|what\s+\w*\s*(?:fund|scheme)"
    r"|ideas?|options?|pick\w*|invest\s+in|put\s+my\s+(?:money|sip)"
    r"|should\s+i\s+(?:invest|buy|put)|where\s+(?:should|to|do|can)\s+i\s+(?:invest|put)"
    # Return/performance RANKING: "most return", "highest returns", "best performing", "top 10y CAGR".
    r"|(?:most|highest|best|top|high|greatest|maximum|max)\s+(?:\w+\s+){0,2}?"
    r"(?:returns?|profits?|cagr|gains?|performing|performer|performance)"
    r"|(?:best|top)[\s-]*(?:performing|returning|performer)"
    # "top small cap funds", "best mutual funds" — a superlative attached to the fund itself.
    r"|(?:top|best)\s+(?:\w+\s+){0,3}?funds?)\b",
    re.IGNORECASE)


def _is_fund_suggestion(text: str) -> bool:
    """True for 'which fund should I invest in?' / 'top 5 mutual funds' — a request for ideas."""
    return bool(_FUND_CONTEXT_RE.search(text) and _FUND_SUGGEST_VERB_RE.search(text))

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

# A question about THIS SYSTEM's reliability rather than about a stock (master-plan-v6 §1 →
# get_methodology). Built like verify._FORECAST_PCT_RE: two ingredients that are each harmless
# alone and only mean something together — a reference to US, next to a word about trustworthiness.
#
# Both halves are needed because either alone is a false-positive machine. "How does a demerger
# work?" has the reliability half; "what do you think of TCS?" has the self half. Only "how
# accurate are you?" has both.
#
# Note what is DELIBERATELY MISSING from the self list: a bare "it". "Is it reliable?" is far more
# likely to be about the stock under discussion than about us, and mis-routing that question would
# prune away every market tool — the router's own rule is that a wrong prune is worse than no prune.
_SELF_WORDS = (r"you|your|yourself|this\s+(?:model|system|assistant|tool|app|thing)"
               r"|the\s+(?:model|system|assistant|tool|app)|amicyt")
_RELIABILITY_WORDS = (
    r"accura(?:te|cy)|reliab(?:le|ility)|trust(?:worthy)?|track\s+record|hit\s+rate|win\s+rate"
    r"|back\s?test(?:ed|ing)?|validat(?:ed|ion|e)|limitations?|methodolog(?:y|ical)"
    r"|how\s+(?:do(?:es)?|did)\s+\w+\s+work|trained|how\s+were\s+you\s+built")
_METHODOLOGY_RE = re.compile(
    rf"(?:(?:{_SELF_WORDS})\W[^.\n]{{0,40}}?(?:{_RELIABILITY_WORDS}))"
    rf"|(?:(?:{_RELIABILITY_WORDS})[^.\n]{{0,40}}?\W(?:{_SELF_WORDS}))",
    re.IGNORECASE,
)

# Three phrasings the pairing above cannot catch, because in each the "self" word IS the object of
# the reliability phrase rather than sitting next to it. Each is written as a whole phrase, with the
# self-reference spelled out, so it stays narrow:
#
#   "how does this work"        — the paired form needs two separate hits and there is only one
#   "can I trust this"          — bare "this"/"it" is allowed HERE, because "trust <object>" pins
#                                 down what the pronoun refers to; standalone it never would
#   "why don't you give a %"    — the one design choice a sceptical user notices first
_ITSELF = r"you|this|it|that|the\s+(?:model|system|assistant|tool|app)|amicyt"
_HOW_IT_WORKS_RE = re.compile(
    rf"\bhow\s+(?:do(?:es)?|did)\s+(?:{_ITSELF})\s+work\b", re.IGNORECASE)
_TRUST_RE = re.compile(
    rf"\b(?:can|should|could)\s+i\s+(?:really\s+)?(?:trust|rely\s+on|believe)\s+"
    rf"(?:{_ITSELF}|your\s+\w+|these)\b", re.IGNORECASE)
# "why … percentage" needs a reference to US as well, in either order. Without that half it was the
# broadest pattern here by far and it swallowed ordinary market questions whole — "why did the stock
# fall 5 percent today?", "why is the dividend yield percentage so low for itc?", "why has the
# probability of a rate cut gone up?" all routed to methodology, which exposes get_methodology and
# NOTHING ELSE. A market question answered with no market tools is the priors-only failure this repo
# is organised against, and it broke the router's own "a wrong prune is worse than no prune" rule.
#
# _SELF_WORDS, not _ITSELF: the bare pronouns are safe in _TRUST_RE because "trust <object>" pins
# down what they point at, and nothing here does — "why is it down 5 percent?" would match on "it".
#
# The `%` alternative sits OUTSIDE the \b…\b group: `%` is not a word character, so \b could never
# be satisfied around it and the branch was dead — "why don't you give a %?", the phrasing this
# pattern was written for, did not match while the four false positives above did. (BUGS C7, M7.)
_PCT_WORDS = (r"(?:\b(?:percent(?:age)?|probabilit(?:y|ies)|exact\s+number|specific\s+number"
              r"|price\s+target)\b|%)")
_WHY_NO_PERCENT_RE = re.compile(
    rf"\bwhy\b(?:"
    rf"[^.\n]{{0,60}}?(?:{_SELF_WORDS})\W[^.\n]{{0,40}}?{_PCT_WORDS}"
    rf"|[^.\n]{{0,60}}?{_PCT_WORDS}[^.\n]{{0,40}}?\W(?:{_SELF_WORDS})"
    rf")", re.IGNORECASE)

_METHODOLOGY_PATTERNS = (_METHODOLOGY_RE, _HOW_IT_WORKS_RE, _TRUST_RE, _WHY_NO_PERCENT_RE)


def is_methodology_question(user_input: str) -> bool:
    """True for 'how accurate are you really?' — a question about US, not about a stock.

    Shared with orchestrator/router.py rather than duplicated there, for the same reason router
    reuses planner._PLANS: two copies of a classifier drift, and the one that drifts is always the
    one nobody is looking at.

    A ticker-ish token vetoes the match outright. "How accurate is your read on INFY?" is a real
    question, but answering it well needs the market tools too — so it falls through to the full
    registry rather than being pruned down to a single self-description tool.
    """
    text = (user_input or "").strip()
    if not text or _symbols(text):
        return False
    return any(pattern.search(text) for pattern in _METHODOLOGY_PATTERNS)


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
    if is_methodology_question(text):
        return "methodology"       # about US, not a stock (v6 §1) — before the keyword fallbacks,
                                   # which would otherwise read "accuracy"/"work" as market words
    if _PORTFOLIO_RE.search(text):
        return "portfolio"         # before `compare`: "which of my holdings is weakest?" is both
    used = [t for t in tools_called if t in _TOOL_TYPE]
    # A fund question is checked before `compare`/tool signals only when NO tool has run yet — once
    # the model actually calls a tool, that (the _TOOL_TYPE map) is the stronger signal. This keeps
    # "compare my two funds" a compare once compare_symbols runs, while a bare "how's the X fund?"
    # plans get_fund_overview up front.
    if not used:
        # A request for fund IDEAS routes to the discovery tool (suggest_funds), and is checked
        # before the plain fund type — "best ELSS fund" is a suggestion, not a single-fund lookup.
        if _is_fund_suggestion(text):
            return "fund_suggest"
        if _FUND_RE.search(text) and not _COMPARE_RE.search(text):
            return "fund"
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

"""Conversation titles — the short label the sidebar's "Recent" list shows.

The title used to be the first user message truncated to 40 chars, which produced a sidebar of
"What should i do to …" × 4: every row identical, none of them saying what the chat was ABOUT.
A title is a summary, not a prefix. This module composes one the way the rest of the app reads a
question — SUBJECT (the stock) + INTENT (what was asked about it) — so the list reads
"TATAMOTORS outlook", "JSW Steel valuation", "INFY: sell or hold?".

ZERO LLM calls, same reasoning as memory.py: Gemini titles its chats with an extra model call,
but the free tier is ~20 calls/day (CLAUDE.md) and a question already spends 2-5 of them. The
domain here is narrow enough that a title is derivable in local code.

Symbols come from the ALLOWLIST in memory.known_symbols(), never a regex over capitalised words —
the BUGS-M1 lesson (that denylist minted a stock called "BUY" and put it in a chat title, which is
exactly the surface this module owns).

Titled from the ANSWER, not just the question, when one is available: the user types "tata moto"
or "what should i do with these", while the assistant's answer always names the company
canonically. That is the same asymmetry memory.condense() relies on.
"""

from __future__ import annotations

import re
from collections import Counter

from db.chats import TITLE_MAX      # the same budget rename_conversation() clamps to

from . import intent
from .memory import known_symbols

_TICKER_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,11}\b")
_MIN_NAME_CHARS = 5          # below this, a ticker matches inside ordinary words (ACE ⊂ "place")

# A market-wide screen — no single company is its subject, however many it names in passing.
_DISCOVERY_RE = re.compile(
    r"\b(which|what|any) (?:stocks?|shares?|names?|companies|picks?)\b|\btop picks?\b"
    r"|\bstocks? (?:to|worth) (?:watch|buy|look)", re.IGNORECASE)

# Acronyms an answer is full of (RSI 28.4, ROE 9.8%). Harmless unless one of them is also a real
# ticker, in which case a chat about INFY would be titled after an indicator. Cheap insurance.
_NOT_SUBJECTS = {"RSI", "MACD", "ROE", "ROCE", "EPS", "PE", "ADX", "MA", "EMA", "SMA", "DMA",
                 "VIX", "CAGR", "YOY", "FY", "NSE", "BSE", "SEBI", "IPO", "AI", "INR", "USD",
                 "GDP", "P", "Q1", "Q2", "Q3", "Q4"}

# "should I buy?", "what do I do with these?" — an advice question, whatever tools ran to answer it.
_ADVICE_RE = re.compile(
    r"\b(should i|shall i|what should i do|what do i do|worth (?:buying|selling|holding|investing)"
    r"|good time to (?:buy|invest|sell|enter|exit)|buy or (?:sell|wait|hold)|invest or wait"
    r"|hold or (?:sell|exit)|do i (?:buy|sell|hold)|a good (?:buy|bet|investment|entry))\b",
    re.IGNORECASE)

# "how good is X for the long term?" — advice too, but ONLY when it's asked about owning the
# thing. "How good is X's ROE?" is a valuation question and must not be titled "buy or wait?".
_QUALITY_RE = re.compile(
    r"\bhow good\b.{0,40}?\b(buy|buying|invest|investment|long[\s-]?term|hold|bet|pick)\b",
    re.IGNORECASE)

# "how has it performed?" — a look backwards, which no question_type captures (it runs the same
# tools an outlook question does). No trailing \b: the verbs are prefixes ("perform" → "performed").
_PERFORMANCE_RE = re.compile(
    r"\bhow (?:has|have|did|is|are)\b.{0,30}?\b(?:perform|done|doing|fared)"
    r"|\bperformance\b|\btrack record\b|\breturns? (?:over|in|this|last)\b", re.IGNORECASE)

# The mirror image: a look forwards. A multi-tool answer is typed "analysis", which buries the
# fact that "how will it perform this week?" is an outlook question.
_OUTLOOK_RE = re.compile(
    r"\bwill\b.{0,25}?\b(?:perform|rise|fall|go|move|do|be)\b|\boutlook\b|\bforecast\b"
    r"|\bnext (?:week|month|quarter|year)\b|\bthis week\b", re.IGNORECASE)

# The user already owns it → the question is "sell or hold?", not "buy or wait?". "…with these"
# counts: nobody asks what to do "with these" about a stock they don't hold.
_HOLDING_RE = re.compile(
    r"\b(i (?:own|hold|have|bought)|my \d|my shares|holding|bought (?:it )?at|average price|avg"
    r"|with (?:these|those|them|my))\b", re.IGNORECASE)

# Filler an opening message leads with; it says nothing about the topic.
_FILLER_RE = re.compile(
    r"^(?:hi|hey|hello)?[\s,]*(?:please|can you|could you|would you|i want to know|i'd like to know"
    r"|i would like to know|tell me|do you know|explain to me)\b[\s,:-]*", re.IGNORECASE)

# question_type values that say nothing specific — "analysis" only means several tools ran.
_VAGUE = {"analysis", "other"}

# question_type (intent.py) → the noun phrase that follows the symbol.
_TOPIC = {
    "price": "price",
    "valuation": "valuation",
    "outlook": "outlook",
    "news": "news",
    "analysis": "analysis",
    "debate": "bull vs bear",
}

# question_type → a title for a question with no company in it at all.
_SUBJECTLESS = {
    "price": "Market prices",
    "valuation": "Valuation basics",
    "outlook": "Market outlook",
    "news": "Market news",
    "analysis": "Market analysis",
    "debate": "Bull vs bear",
}


def _collapse(text: str) -> str:
    """Letters and digits only — so "hcl tech" and "HCLTECH" become the same string."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _named_in(text: str, known: frozenset[str]) -> list[str]:
    """Allowlisted symbols the user SPELLED OUT, in the order they appear ("jsw steel" → JSWSTEEL).

    Length-gated: a 3-letter ticker would match inside ordinary words (ACE ⊂ "place"), and an
    invented subject is the failure this whole module is built to avoid.
    """
    flat = _collapse(text)
    found = [(flat.index(_collapse(s)), s) for s in known
             if len(s) >= _MIN_NAME_CHARS and _collapse(s) in flat]
    return [s for _, s in sorted(found)]


def _subjects(user_msg: str, answer: str | None, symbols: list[str] | None) -> list[str]:
    """The stocks a chat is ABOUT, best first. Allowlist-only; may be empty.

    Three sources, in descending order of trust:

    1. `symbols` — what the TOOLS actually fetched (model.py records the resolved symbol on the
       trace). Ground truth: the pipeline already turned "hcl tech" into HCLTECH.
    2. The user's own words — an uppercase ticker, or a company name spelled out.
    3. The answer's prose, but ONLY for a symbol the question is anchored on. This is the one that
       bit us: asked "good time to buy hcl tech?", the answer wrote "HCL Tech" (with a space, so
       no ticker to find) while naming TCS once as a peer — and the chat got titled "TCS: buy or
       wait?". Naming the wrong company is the worst outcome there is (CLAUDE.md), so an
       unanchored peer is now discarded and the chat keeps a generic title instead.
    """
    known = known_symbols()

    def tickers(text: str) -> list[str]:
        return [t for t in _TICKER_RE.findall(text or "")
                if t in known and t not in _NOT_SUBJECTS]

    if symbols:
        return [s for s in dict.fromkeys(symbols) if s not in _NOT_SUBJECTS]

    from_user = list(dict.fromkeys(tickers(user_msg))) or _named_in(user_msg, known)
    if from_user:
        return from_user

    ranked = [s for s, _ in Counter(tickers(answer or "")).most_common()]
    return [s for s in ranked if _collapse(s) in _collapse(user_msg)]


def _fallback(user_msg: str) -> str:
    """No company, no recognised intent — tidy the question itself into a label."""
    text = " ".join((user_msg or "").split())
    text = _FILLER_RE.sub("", text).strip(" ,.:;-")
    if not text:
        return "New chat"
    text = text[0].upper() + text[1:]
    return _clip(text)


def _clip(text: str) -> str:
    """Cut to TITLE_MAX on a word boundary (a title that ends mid-word looks broken)."""
    if len(text) <= TITLE_MAX:
        return text
    cut = text[:TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,.:;-")
    return (cut or text[:TITLE_MAX].rstrip()) + "…"


def make_title(user_msg: str, tools_called: list[str] | None = None,
               answer: str | None = None, symbols: list[str] | None = None) -> str:
    """A short, topical title for a conversation. Never raises, never returns empty.

    Call it twice: once with the question alone (the row needs a title the moment it's created),
    then again once the model has run, passing `tools_called`, the `answer`, and the `symbols` the
    tools resolved (`trace["symbols"]`) — that second call is the one that titles accurately.
    """
    try:
        got = intent.extract_intent(user_msg, tools_called or [])
        qtype = got["question_type"]
        text = user_msg or ""

        # Discovery FIRST, and it never takes a subject: "which stocks should I check?" runs
        # get_prediction on a few candidates, and titling the chat after whichever one came back
        # first ("ABB: buy or wait?") misrepresents a market-wide screen as a question about ABB.
        if qtype == "discovery" or _DISCOVERY_RE.search(text):
            if re.search(r"\b(gainers?|losers?|movers?)\b", text, re.IGNORECASE):
                return "Today's top movers"
            if re.search(r"\bsectors?\b", text, re.IGNORECASE):
                return "Sector overview"
            # Qualify by horizon, or every screen in the sidebar reads "Stocks to watch".
            return {"short": "Stocks to watch this week",
                    "long": "Long-term stock ideas"}.get(got.get("horizon"), "Stocks to watch")

        syms = _subjects(user_msg, answer, symbols)
        sym = syms[0] if syms else None

        if qtype == "portfolio":
            if re.search(r"\b(diversif|concentrat|exposure|allocation)", text, re.IGNORECASE):
                return "Portfolio diversification"
            if re.search(r"\b(p&l|pnl|profit|loss|returns?|performance)\b", text, re.IGNORECASE):
                return "Portfolio performance"
            return "Portfolio review"

        if qtype == "compare" and len(syms) >= 2:
            return _clip(f"{syms[0]} vs {syms[1]}")

        if sym and (_ADVICE_RE.search(text) or _QUALITY_RE.search(text)):
            holding = got.get("cost_basis") or _HOLDING_RE.search(text)
            return _clip(f"{sym}: {'sell or hold?' if holding else 'buy or wait?'}")

        if sym and _PERFORMANCE_RE.search(text):
            return _clip(f"{sym} performance")

        # "analysis" only means "several tools ran", which buries the fact that "how will it do
        # this week?" is an outlook question. It never overrides a type the tools pinned down.
        if sym and qtype in _VAGUE and _OUTLOOK_RE.search(text):
            return _clip(f"{sym} outlook")

        if sym:
            return _clip(f"{sym} {_TOPIC.get(qtype, 'analysis')}")

        # No subject, but the question is plainly ABOUT something we couldn't name (an advice
        # question always is). "Valuation basics" would be a lie about a chat asking whether to buy
        # a specific company, so hand the user their own words back instead.
        if _ADVICE_RE.search(text) or _QUALITY_RE.search(text):
            return _fallback(user_msg)

        return _SUBJECTLESS.get(qtype) or _fallback(user_msg)
    except Exception:
        return _fallback(user_msg)   # a title is cosmetic; it must never break an answer

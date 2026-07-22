"""Conversation condensation — master-plan-v4 P0 ("trim or summarize once a session gets long").

Verbatim history is capped (MAX_HISTORY_MESSAGES in model.py) so tokens — and free-tier cost —
stay bounded. Before this module the older turns were simply DROPPED, so a long chat forgot which
stock it was about: exactly the failure P0 names. Now the dropped turns are condensed into one
compact block that rides along as the first history turn, so "what about its fundamentals?" still
resolves 30 turns in.

ZERO LLM calls, on purpose. Summarising with Gemini would cost an extra call per turn and the free
tier is ~20/day (CLAUDE.md). Everything here is local text processing over what intent.py already
extracts.

Symbols come from an ALLOWLIST, not a denylist — the same lesson as BUGS M1, where every
capitalised word in a chat title became a "symbol" and produced chips about a stock called "BUY".
The space of capitalised English words is unbounded; the space of real tickers is a list we have.
A missed symbol costs a little context. An invented one points the analyst at the wrong company,
which CLAUDE.md calls the worst outcome there is.
"""

from __future__ import annotations

import re
from functools import lru_cache

from . import intent

MAX_SYMBOLS = 5              # keep the block short — it is a hint, not a transcript
_TICKER_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,11}\b")

_HORIZON_WORDS = {"short": "short-term (days/weeks)",
                  "medium": "medium-term (months)",
                  "long": "long-term (years)"}


@lru_cache(maxsize=1)
def known_symbols() -> frozenset[str]:
    """Symbols we'll accept out of free text: the scan universe ∪ everything ever cached.

    Both sources are best-effort. scan_universe.csv is network-free (~Nifty 500); `instruments`
    covers the long tail, because any symbol discussed in THIS conversation was cached by the
    tools that answered about it. Populated lazily — the first condense() happens on turn ~11,
    by which point the conversation's symbols are all in the table.
    """
    symbols: set[str] = set()
    try:
        from data_pipeline.sectors import constituent_map
        symbols |= set(constituent_map())
    except Exception:
        pass
    try:
        from db.client import get_supabase, select_all
        rows = select_all(get_supabase().table("instruments").select("symbol"))
        symbols |= {r["symbol"] for r in rows if r.get("symbol")}
    except Exception:
        pass                  # offline / no DB — the scan universe alone still condenses sanely
    return frozenset(symbols)


def _symbols_in(text: str) -> list[str]:
    """Canonical symbols mentioned in one turn, in order, deduped."""
    known = known_symbols()
    return list(dict.fromkeys(t for t in _TICKER_RE.findall(text or "") if t in known))


def condense(turns: list[dict]) -> str | None:
    """One compact recap of `turns` (the history being dropped), or None if there's nothing to say.

    Reads BOTH roles: the user names the company loosely ("tata steel"), the assistant's answer
    always names it canonically (TATASTEEL), so the assistant turns are the reliable source of
    symbols. The user's turns are the only source of what the user told us about themselves
    (holdings, horizon) — the facts most costly to forget.
    """
    if not turns:
        return None

    symbols: list[str] = []
    cost_basis: dict | None = None
    horizon: str | None = None
    topics: list[str] = []

    for turn in turns:
        text = (turn.get("content") or "").strip()
        if not text:
            continue
        for sym in _symbols_in(text):
            if sym not in symbols:
                symbols.append(sym)
        if turn.get("role") == "assistant":
            continue
        # Only the user's own words describe the user. Later turns win — a person who says
        # "actually I'm holding for 10 years" has revised the horizon they gave earlier.
        got = intent.extract_intent(text, [])
        cost_basis = got.get("cost_basis") or cost_basis
        horizon = got.get("horizon") or horizon
        qtype = got.get("question_type")
        if qtype and qtype != "other" and qtype not in topics:
            topics.append(qtype)

    lines: list[str] = []
    if symbols:
        lines.append(f"Stocks already discussed: {', '.join(symbols[:MAX_SYMBOLS])}.")
    if topics:
        lines.append(f"Topics covered: {', '.join(topics[:4])}.")
    if cost_basis:
        qty, price = cost_basis.get("quantity"), cost_basis.get("price")
        if qty and price:
            lines.append(f"The user mentioned holding {qty:g} shares at ₹{price:g}.")
    if horizon:
        lines.append(f"The user's stated horizon: {_HORIZON_WORDS.get(horizon, horizon)}.")
    if not lines:
        return None

    return ("[Recap of earlier turns in this conversation, condensed. Use it to resolve references "
            "like \"it\" or \"that stock\" and to remember what the user told you about themselves. "
            "It is NOT a data source — re-fetch with your tools any figure you intend to cite.]\n"
            + "\n".join(lines))

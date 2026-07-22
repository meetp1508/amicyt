"""Starter suggestion chips for the empty state — the "right way" chatbots do it.

Shown only before a chat starts (the frontend hides them on the first message). Personalized
for signed-in users from the stock symbols in their recent chats; a curated market pool covers
new/anonymous users. Every chip is templated from `{symbol} × {market-intent}` or the market
topic pool, so a suggestion is **always** stock-market related by construction — never free text.
Zero LLM cost, instant, and it varies per load (light randomisation) so it feels fresh.
"""

from __future__ import annotations

import random
import re
from functools import lru_cache

# Popular NSE names → canonical symbol, for spotting what a user asked about in past titles.
_ALIASES: dict[str, list[str]] = {
    "RELIANCE": ["reliance", "ril"],
    "TCS": ["tcs", "tata consultancy"],
    "INFY": ["infosys", "infy"],
    "HDFCBANK": ["hdfc bank", "hdfcbank"],
    "ICICIBANK": ["icici bank", "icicibank", "icici"],
    "SBIN": ["sbi", "state bank"],
    "ITC": ["itc"],
    "TATASTEEL": ["tata steel", "tatasteel"],
    "LT": ["larsen", "l&t"],
    "BHARTIARTL": ["airtel", "bharti"],
    "HINDUNILVR": ["hul", "hindustan unilever"],
    "WIPRO": ["wipro"],
    "ADANIENT": ["adani enterprises", "adanient"],
    "MARUTI": ["maruti"],
    "AXISBANK": ["axis bank", "axisbank"],
    "SUNPHARMA": ["sun pharma", "sunpharma"],
    # Tata Motors demerged (Oct 2025) — TATAMOTORS is dead, don't ever chip it. See
    # data_pipeline/resolve.py `_RETIRED`. Bare "tata motors" is now ambiguous, so it maps
    # to neither: the model asks which.
    "TMPV": ["tata motors passenger", "tmpv"],
    "TMCV": ["tata motors commercial", "tmcv"],
    "BAJFINANCE": ["bajaj finance", "bajfinance"],
    "KOTAKBANK": ["kotak", "kotakbank"],
    "HCLTECH": ["hcl tech", "hcltech", "hcl"],
}

@lru_cache(maxsize=1)
def _known_symbols() -> frozenset[str]:
    """Every symbol we'll accept from a chat title: the aliases above ∪ the scan universe.

    An ALLOWLIST, deliberately. This used to be a denylist over `\\b[A-Z][A-Z&]{2,11}\\b` — every
    capitalised word in a chat title became a "symbol", so titles like "Should I BUY NOW?" or
    "What does DEBT to equity mean?" produced chips reading *"BUY 6-month outlook"* and
    *"BUY vs NOW"*. No denylist can win that: the space of capitalised English words is unbounded,
    while the space of real tickers is a list we already have.
    """
    symbols = set(_ALIASES)
    try:
        from data_pipeline.sectors import constituent_map
        symbols |= set(constituent_map())
    except Exception:
        pass                      # aliases alone still give sane chips
    return frozenset(symbols)

_SYMBOL_TEMPLATES = [
    "Latest news on {s}",
    "Is {s} a buy right now?",
    "{s} valuation vs its history",
    "{s} 6-month outlook",
    "What are {s}'s P/E and ROE?",
    "How has {s} performed lately?",
    "Bull vs bear case for {s}",   # Phase-1: surfaces the debate feature
]

_TOPIC_POOL = [
    "Nifty 50 outlook this week",
    "Today's top Nifty gainers",
    "Explain the P/E ratio",
    "ROCE vs ROE — what's better?",
    "Which sectors look strong now?",
    "How do I read RSI?",
    "Large-caps vs mid-caps right now",
    "What is a good dividend yield?",
]

# Popular symbols used to seed chips for brand-new users (no history yet).
_SEED_SYMBOLS = list(_ALIASES.keys())

_N = 3  # chips to show


def extract_symbols(texts: list[str]) -> list[str]:
    """Canonical symbols mentioned across `texts` (most-recent-first order preserved, unique).

    Only symbols we actually recognise (see _known_symbols) — a chat title is free text, and
    inventing a ticker out of it produces chips about a stock called "BUY".
    """
    seen: list[str] = []
    known = _known_symbols()

    def add(sym: str) -> None:
        if sym not in seen:
            seen.append(sym)

    for text in texts:
        if not text:
            continue
        low = text.lower()
        for sym, aliases in _ALIASES.items():
            for term in (sym.lower(), *aliases):
                if re.search(rf"\b{re.escape(term)}\b", low):
                    add(sym)
                    break
        for tok in re.findall(r"\b[A-Z][A-Z0-9&]{1,11}\b", text):
            if tok in known:
                add(tok)
    return seen


def _chip_for(sym: str) -> str:
    return random.choice(_SYMBOL_TEMPLATES).format(s=sym)


def build_suggestions(history_texts: list[str], *, logged_in: bool = False) -> list[str]:
    """Return exactly _N stock-market starter chips, personalised when history is available."""
    chips: list[str] = []
    symbols = extract_symbols(history_texts) if logged_in else []

    if symbols:
        # Personalised: chips about the user's recent stocks (+ a comparison when 2+ seen).
        for sym in symbols[:2]:
            chips.append(_chip_for(sym))
        if len(symbols) >= 2:
            chips.append(f"{symbols[0]} vs {symbols[1]}")
        pool = _TOPIC_POOL[:]
        random.shuffle(pool)
        for t in pool:
            if len(chips) >= _N:
                break
            if t not in chips:
                chips.append(t)
    else:
        # New/anonymous: a fresh mix of popular stocks + market topics.
        seeds = random.sample(_SEED_SYMBOLS, k=min(2, len(_SEED_SYMBOLS)))
        pool = [_chip_for(s) for s in seeds] + _TOPIC_POOL[:]
        random.shuffle(pool)
        for t in pool:
            if len(chips) >= _N:
                break
            if t not in chips:
                chips.append(t)

    # Dedupe while preserving order, then guarantee exactly _N.
    out: list[str] = []
    for c in chips:
        if c not in out:
            out.append(c)
    for t in _TOPIC_POOL:
        if len(out) >= _N:
            break
        if t not in out:
            out.append(t)
    return out[:_N]

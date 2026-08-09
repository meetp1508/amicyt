"""A small CURATED universe of well-known mutual funds per category — backs suggest_funds.

The fund feature (v6 §4) could look up a fund the user NAMES (get_fund_overview) but had no way to
ANSWER "which fund should I invest in?" / "top 5 mutual funds for my strategy": there is no tool that
ENUMERATES funds. The model cannot invent scheme names (the whole of resolve_fund.py exists to stop
it guessing a fund's identity), so it retreated to describing sectors — leaving the user with no
actionable names at all. (BUGS M14.)

This module is the enumeration primitive suggest_funds needs, and it is deliberately a *curated*
list rather than a live screen of AMFI's ~17.5k schemes, for two reasons that both come straight
from this repo's rules:

  * **Bounded fetch (hard-rule #6).** Ranking every flexi-cap fund by return would mean fetching CAGRs
    for dozens of schemes on one question. A curated ~7-per-category list keeps a suggestion to the
    same handful of cache-first fetches a single-symbol question makes.
  * **Real names only, never fabricated.** Every entry here is a real, large, long-established scheme.
    suggest_funds still runs each through resolve_fund + ingest_fund, so a name that has gone
    ambiguous or dark is SKIPPED, never guessed — the list is a candidate pool, not an assertion.

These are NOT "the best funds" and this file encodes no such claim. The order funds are shown in is
decided at query time by their PAST 5-year CAGR (a fact), and the payload/prompt both say plainly it
is a starting shortlist to research, not a recommendation or a ranking of what to buy. Keeping the
list broad and category-based is what makes it honest: the value is "here are real, established funds
in the category that fits your gap", not "here is what will go up".

Maintenance: the categories are the broad, stable ones a diversifying retail investor asks about.
The constituent funds change rarely (these are the large, decade-old schemes in each category); when
they do, edit the lists here — no schema, no migration.
"""

from __future__ import annotations

import re
from typing import Any

# category (canonical, matches the label a human would say) → real, well-established schemes in it,
# each pinned to its exact **AMFI Direct-Growth scheme code**. The code is what makes this safe:
# resolve_fund resolves a bare code DIRECTLY and never ambiguously (a fund NAME here does not — e.g.
# "UTI Nifty 50 Index" ties with "UTI Nifty Next 50 Index", a genuinely different index, so the
# resolver correctly refuses it and the fund would be silently skipped). The codes were looked up
# once against the live AMFI NAVAll index (data_pipeline/resolve_fund._amfi_index); the human name
# beside each is documentation and a display fallback for an un-migrated DB. suggest_funds passes the
# CODE to the same resolve_fund + ingest_fund path a user-typed fund takes, so the plan is pinned to
# Direct-Growth and the displayed scheme name comes from the real fetched fund_details.
#
# A handful of Direct-Growth funds carry a rename in their live AMFI name (SEBI's 2024
# Bluechip → Large Cap re-categorisation): ICICI/SBI/Canara "Bluechip" are now "Large Cap", and
# Kotak "Equity Hybrid" is now "Aggressive Hybrid". The code is stable across the rename.
CURATED_FUNDS: dict[str, list[tuple[str, str]]] = {
    "Flexi Cap": [
        ("122639", "Parag Parikh Flexi Cap"),
        ("118955", "HDFC Flexi Cap"),
        ("120843", "Quant Flexi Cap"),
        ("120166", "Kotak Flexicap"),
        ("120662", "UTI Flexi Cap"),
        ("120564", "Aditya Birla Sun Life Flexi Cap"),
        ("133839", "PGIM India Flexi Cap"),
    ],
    "Large Cap": [
        ("118632", "Nippon India Large Cap"),
        ("118825", "Mirae Asset Large Cap"),
        ("120586", "ICICI Prudential Large Cap"),      # erstwhile Bluechip
        ("119598", "SBI Large Cap"),                   # erstwhile Bluechip
        ("118269", "Canara Robeco Large Cap"),         # erstwhile Bluechip
        ("120465", "Axis Large Cap"),
    ],
    "Nifty 50 Index": [
        ("120716", "UTI Nifty 50 Index"),
        ("119063", "HDFC Nifty 50 Index"),
        ("120620", "ICICI Prudential Nifty 50 Index"),
        ("119827", "SBI Nifty Index"),
        ("118741", "Nippon India Index Nifty 50"),
        ("119288", "Tata Nifty 50 Index"),
        ("147794", "Motilal Oswal Nifty 50 Index"),
    ],
    "Mid Cap": [
        ("127042", "Motilal Oswal Midcap"),
        ("118989", "HDFC Mid Cap"),
        ("118668", "Nippon India Growth (Mid Cap)"),
        ("125307", "PGIM India Midcap"),
        ("120505", "Axis Midcap"),
        ("120841", "Quant Mid Cap"),
    ],
    "Small Cap": [
        ("118778", "Nippon India Small Cap"),
        ("120828", "Quant Small Cap"),
        ("130503", "HDFC Small Cap"),
        ("125354", "Axis Small Cap"),
        ("125497", "SBI Small Cap"),
        ("120164", "Kotak Small Cap"),
        ("151130", "HSBC Small Cap"),
    ],
    "ELSS": [
        ("120847", "Quant ELSS Tax Saver"),
        ("135781", "Mirae Asset ELSS Tax Saver"),
        ("147481", "Parag Parikh ELSS Tax Saver"),
        ("118285", "Canara Robeco ELSS Tax Saver"),
        ("118473", "Bandhan ELSS Tax Saver"),
        ("119242", "DSP ELSS Tax Saver"),
    ],
    "Balanced Advantage": [
        ("118968", "HDFC Balanced Advantage"),
        ("120377", "ICICI Prudential Balanced Advantage"),
        ("118615", "Edelweiss Balanced Advantage"),
        ("118736", "Nippon India Balanced Advantage"),
        ("144335", "Kotak Balanced Advantage"),
        ("149134", "SBI Balanced Advantage"),
    ],
    "Aggressive Hybrid": [
        ("120251", "ICICI Prudential Equity & Debt"),
        ("119609", "SBI Equity Hybrid"),
        ("118272", "Canara Robeco Equity Hybrid"),
        ("134813", "Mirae Asset Aggressive Hybrid"),
        ("119062", "HDFC Hybrid Equity"),
        ("133035", "Kotak Aggressive Hybrid"),         # erstwhile Equity Hybrid
    ],
}

# Free-text a user (or the model) might name → the canonical category key above. First matching
# pattern wins, so more specific patterns ("nifty next 50" is NOT a Nifty 50 fund) come first.
_CATEGORY_ALIASES: list[tuple[str, str]] = [
    (r"flexi\s*cap|flexicap|multi\s*cap", "Flexi Cap"),
    (r"nifty\s*50|index\s+fund|\bindex\b|passive|large\s*cap\s+index", "Nifty 50 Index"),
    (r"large\s*cap|blue\s*chip|bluechip|top\s*100", "Large Cap"),
    (r"mid\s*cap|midcap|emerging", "Mid Cap"),
    (r"small\s*cap|smallcap", "Small Cap"),
    (r"elss|tax\s*saver|tax[\s-]*saving|80c|tax\s+planning", "ELSS"),
    (r"balanced\s*advantage|dynamic\s+asset|baf\b", "Balanced Advantage"),
    (r"aggressive\s*hybrid|equity\s*(?:&|and)\s*debt|hybrid\s+equity", "Aggressive Hybrid"),
]


# The categories that are PURE EQUITY. Balanced Advantage and Aggressive Hybrid are deliberately
# out: they hold bonds, so their return is not comparable to a small-cap fund's on a raw ranking,
# and a user who says "equity" has not asked for a hybrid.
EQUITY_CATEGORIES: tuple[str, ...] = (
    "Flexi Cap", "Large Cap", "Nifty 50 Index", "Mid Cap", "Small Cap", "ELSS",
)

# Words that name a BREADTH rather than one category — "equity funds", "any fund", "all categories".
# These are not a failed category lookup, they are a legitimate *scope*: see resolve_scope.
_EQUITY_SCOPE_RE = re.compile(r"\b(equity|equities|stock\s+funds?|growth\s+funds?)\b", re.IGNORECASE)
_ALL_SCOPE_RE = re.compile(r"^\s*(all|any|anything|all\s+categories|overall|general|diversified)\s*$",
                           re.IGNORECASE)


def category_names() -> list[str]:
    """The canonical category labels suggest_funds keeps a curated list for."""
    return list(CURATED_FUNDS)


def resolve_scope(text: str | None) -> tuple[str | None, list[tuple[str, str]] | None, str | None]:
    """Map the user's category words to (canonical_category, seed_pairs, scope_label).

    Wider than resolve_category, because a category lookup is the WRONG question for the words users
    actually type. "top 5 funds from equity" names a breadth, not one of the eight curated
    categories — and resolve_category, having only "match one category or fail", returned None, so
    suggest_funds answered a plain, answerable question with "'equity' isn't a fund category I keep a
    curated list for" and a list of eight categories, six of which ARE equity (BUGS M16).

    Returns (None, None, None) only when the words name nothing we cover, which is still an honest
    refusal — it just no longer fires on the most common phrasing there is.
    """
    t = (text or "").strip()
    if not t:
        return None, None, None
    exact = resolve_category(t)
    if exact:                                   # a real single category wins over any breadth word
        return exact, CURATED_FUNDS[exact], f"curated {exact} funds"
    if _ALL_SCOPE_RE.match(t):
        return None, [(c, n) for c, n, _ in all_curated()], "curated funds across all categories"
    if _EQUITY_SCOPE_RE.search(t):
        pairs = [(c, n) for cat in EQUITY_CATEGORIES for c, n in CURATED_FUNDS[cat]]
        return None, pairs, ("curated EQUITY funds across "
                             + ", ".join(EQUITY_CATEGORIES))
    return None, None, None


def all_curated() -> list[tuple[str, str, str]]:
    """(amfi_code, display_name, category) for EVERY curated fund, across all categories.

    The candidate pool for a cross-category "which funds returned the most?" ranking — bounded to
    this list by design, which is why the ranking can honestly say it is over a curated set of
    established funds, not the entire ~1,000-fund market (which no free-tier tool can fetch).
    """
    return [(code, name, cat) for cat, lst in CURATED_FUNDS.items() for code, name in lst]


def resolve_category(text: str | None) -> str | None:
    """Map free-text ('flexi', 'index fund', 'tax saver') to a canonical category key, or None.

    None means "not a category I keep a curated list for" — the caller then tells the user which
    categories ARE covered rather than guessing a fund from a category it doesn't know.
    """
    t = (text or "").strip().lower()
    if not t:
        return None
    if text in CURATED_FUNDS:                       # already a canonical key
        return text
    for pattern, canonical in _CATEGORY_ALIASES:
        if re.search(pattern, t):
            return canonical
    return None


def _top_sector(overview: dict[str, Any]) -> tuple[str | None, float | None]:
    """The largest single-stock SECTOR bucket and its % of the stock sleeve, from a portfolio view."""
    exposure = overview.get("sector_exposure") or []
    if not exposure:
        return None, None
    top = exposure[0]
    return top.get("sector"), top.get("weight_pct")


def categories_for_portfolio(overview: dict[str, Any] | None
                             ) -> tuple[str, list[dict[str, str]], str]:
    """Pick a diversifying fund category for THIS user's book. Returns (primary, others, basis).

    `primary` is the one category suggest_funds actually pulls funds for (bounded fetch); `others`
    are named-only "also consider" categories with a one-line reason each (no fetch). `basis` is a
    plain-language, FACT-grounded explanation of why — quoting the user's own concentration numbers,
    never a forecast. The default (no visible book) is a broad, diversified core, which is the honest
    starting point when we can't tailor.

    This is deliberately conservative: a concentrated single-sector equity book is diversified by a
    BROAD-market fund, so the primary is Flexi Cap for almost everyone. The reasons differ, grounded
    in what the portfolio actually shows.
    """
    core_others = [
        {"category": "Nifty 50 Index",
         "reason": "a low-cost passive broad-market core (large-cap, index-tracking)"},
        {"category": "Balanced Advantage",
         "reason": "adds bonds alongside equity to cushion the swings"},
    ]

    # No signed-in book, an error, or no saved holdings — can't tailor, so suggest a diversified core.
    if (not overview or overview.get("error") or not overview.get("holdings_count")):
        return ("Flexi Cap", core_others,
                "a diversified core to start from (no saved portfolio to tailor these to)")

    conc = overview.get("concentration") or {}
    reading = conc.get("reading")                    # 'concentrated' | 'moderately concentrated' | ...
    top_holding = conc.get("top_holding")
    top_holding_pct = conc.get("top_holding_pct")
    sector, sector_pct = _top_sector(overview)
    holds_funds = bool(overview.get("funds"))

    concentrated = reading in ("concentrated", "moderately concentrated")
    single_sector = sector_pct is not None and sector_pct >= 40

    if concentrated or single_sector:
        bits = []
        if reading:
            bits.append(f"your directly-held stocks are {reading}")
        if top_holding and top_holding_pct is not None:
            bits.append(f"{top_holding} alone is {top_holding_pct}% of the stock sleeve")
        if sector and sector_pct is not None:
            bits.append(f"~{sector_pct}% sits in {sector}")
        basis = ("; ".join(bits) + " — a broad-market fund spreads that single-name/single-sector "
                 "risk across many companies at once")
        # If they already hold a fund, drop the "add bonds" nudge and lean fully into broadening equity.
        others = ([core_others[0]] if holds_funds else core_others)
        return ("Flexi Cap", others, basis)

    # Already reasonably spread across stocks — broaden by SIZE rather than pile on more large-caps.
    return ("Flexi Cap",
            [{"category": "Mid Cap", "reason": "adds mid-size growth exposure a large-cap book lacks"},
             {"category": "Nifty 50 Index", "reason": "a low-cost broad-market core"}],
            "your stock book is already reasonably spread — these broaden it further, by style and size")

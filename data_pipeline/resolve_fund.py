"""Resolve a mutual-fund name/code to a canonical AMFI scheme — master-plan-v6 §4.

The fund analogue of data_pipeline/resolve.py, and it faces the SAME danger in a sharper form:
answering about the wrong thing. For funds the trap is not a fuzzy company match, it is the PLAN.
"Parag Parikh Flexi Cap" matches four live schemes — Direct/Regular × Growth/IDCW — and the
Direct-vs-Regular gap is a real, recurring difference in return (Regular carries a higher expense
that eats ~0.5-1%/yr). Quoting one plan's number while the user holds the other misstates their
return.

So resolution has two distinct jobs, exactly mirroring resolve.py's accept-vs-refuse split:

  * DIFFERENT underlying funds → AMBIGUOUS. A search for "HDFC" spans dozens of genuinely different
    funds; picking one would be the fund version of TATASTEEL-vs-MCX. Return the candidates and let
    the tool ask (`ambiguous_funds`), never fetch.
  * ONE underlying fund, several PLANS → NOT ambiguous, but the choice is stated. These are share
    classes of the SAME portfolio (identical category, strategy, holdings); only NAV level and
    expense differ. We resolve to a sensible default — Direct-Growth, the lowest-cost class — and
    hand back the alternatives + a note so the tool says WHICH plan its figures are for and offers
    to switch. That is honest (we name the plan) and usable (no interrogation for the common case).

An exact AMFI scheme code always resolves directly and never asks — the user has already pinned the
plan. Best-effort throughout: any network hiccup returns None, and the tool degrades to "couldn't
find that fund" rather than crashing.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import requests

_UA = {"User-Agent": "Mozilla/5.0 (compatible; StockAI/1.0)"}
_SEARCH_URL = "https://api.mfapi.in/mf/search"
_SCHEME_URL = "https://api.mfapi.in/mf"          # /{code} or /{code}/latest
# AMFI's full daily NAV dump — the COMPLETE scheme universe (~17.5k rows), the search source.
# mfapi's own /search is incomplete (it misses e.g. "SBI Blue Chip" outright), so we resolve names
# against this and use mfapi only for the NAV HISTORY that CAGR needs. Fetched once per process per
# day (like the market frame in infer.py), not per query — it is ~1.6MB.
_AMFI_NAV_URL = "https://www.amfiindia.com/spages/NAVAll.txt"

# The plan/option vocabulary AMFI scheme names carry. Stripping these leaves the underlying fund
# name, which is how we tell "same fund, different share class" from "different funds".
_PLAN_WORDS = ("direct", "regular")
_OPTION_WORDS = ("growth", "idcw", "dividend", "payout", "reinvestment")
_NOISE_WORDS = _PLAN_WORDS + _OPTION_WORDS + ("plan", "option")

# The same vocabulary as a token -> canonical-label map, for reading a name's trailing plan/option
# and for spotting the plan a USER asked for. Excludes the structural words ("plan", "option"),
# which say nothing about WHICH share class is meant.
_PLAN_TOKENS = {"direct": "Direct", "regular": "Regular"}
_OPTION_TOKENS = {"growth": "Growth", "idcw": "IDCW", "dividend": "IDCW",
                  "payout": "IDCW", "reinvestment": "IDCW"}
_PLAN_OPTION_WORDS = frozenset(_PLAN_WORDS) | frozenset(_OPTION_WORDS)

_MF_PREFIX = "MF:"                               # instruments.symbol for a fund: 'MF:<amfi_code>'


def amfi_code_from_symbol(symbol: str) -> str | None:
    """'MF:122639' -> '122639'. None if it isn't a fund symbol."""
    s = (symbol or "").strip()
    return s[len(_MF_PREFIX):] if s.upper().startswith(_MF_PREFIX) else None


def symbol_for_code(amfi_code: str | int) -> str:
    """'122639' -> 'MF:122639' — the instruments.symbol for a fund scheme."""
    return f"{_MF_PREFIX}{str(amfi_code).strip()}"


def is_fund_query(query: str) -> bool:
    """A cheap positive test for 'this looks like a mutual fund, not a stock'.

    Deliberately conservative — it only says YES on strong fund signals (an MF: symbol, an AMFI-style
    bare code, or fund vocabulary in the text). A false NO just means the stock path is tried first;
    a false YES would send a stock name to the fund resolver, so we keep the bar high.
    """
    q = (query or "").strip()
    if not q:
        return False
    if amfi_code_from_symbol(q):
        return True
    # NOT "amc". An AMC is a LISTED COMPANY — UTIAMC, HDFCAMC, ABSLAMC and NAM-INDIA all trade on
    # the NSE — so treating it as fund vocabulary sent a stock straight past the stock resolver.
    # db.portfolio.canonical_symbol then rejected the fund lookup as ambiguous and RAISED, so a
    # user adding their UTI AMC *shares* was told "that fund name matches several schemes" (400).
    # Same lesson CLAUDE.md records for SBI Funds: an asset manager is a company. (BUGS H6.)
    return bool(re.search(r"\b(mutual\s+fund|\bfund\b|\bnav\b|\bsip\b|\bscheme\b|elss"
                          r"|flexi\s*cap|large\s*cap|mid\s*cap|small\s*cap|index\s+fund"
                          r"|nifty\s+\d+\s+index|liquid\s+fund|debt\s+fund)\b", q, re.I))


def _tokens_of(text: str) -> list[str]:
    """Lowercase alphanumeric words, in order. The one tokenizer this module reasons with."""
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


# AMFI spells IDCW out in full about as often as it abbreviates it, and usually with no delimiter
# in front of it ("SBI Large Cap Fund Direct Plan Income Distribution cum Capital Withdrawal
# Option"). Folded to the abbreviation so the suffix-stripping below sees one option word, not five
# ordinary ones.
_IDCW_PHRASE_RE = re.compile(
    r"income\s+distribution\s+cum\s+capital\s+withdrawal(?:\s+option)?", re.I)
# A rename note, which the fund carries around forever and spells inconsistently between its own
# plans ("(formerly known as Indiabulls Blue Chip Fund)" vs "…Bluechip Fund)"). It is not part of
# the fund's identity, so it must not split one fund's plans into several families.
_RENAME_PAREN_RE = re.compile(r"\([^()]*\b(?:formerly|erstwhile|known\s+as)\b[^()]*\)", re.I)


# Payout FREQUENCIES. They only ever qualify an option ("Daily IDCW", "Monthly Dividend"), so they
# have to come off with it — otherwise the strip stops at "monthly" and strands the "Direct Plan"
# in front of it, which splits one fund's Direct and Regular plans into two families.
_FREQUENCY_WORDS = ("daily", "weekly", "fortnightly", "monthly", "quarterly",
                    "yearly", "annual", "half", "semi", "bonus")
_PLAN_SEGMENT_WORDS = frozenset(_NOISE_WORDS) | frozenset(_FREQUENCY_WORDS)


def _is_plan_run(tokens: list[str]) -> bool:
    """True when these tokens are plan/option vocabulary AND at least one is a real plan word.

    The second half is the guard. Without it a bare frequency word counts as a plan suffix, and
    "LIC MF ULIS (… reducing cover monthly)" would strip down to the same name as its half-yearly
    sibling — re-creating, in a new place, exactly the different-funds-merged bug this is fixing.
    A frequency only comes off when it is travelling with a genuine plan/option word.
    """
    return (bool(tokens)
            and all(t in _PLAN_SEGMENT_WORDS for t in tokens)
            and any(t in _NOISE_WORDS for t in tokens))


def _is_plan_segment(segment: str) -> bool:
    """True when a name segment is nothing BUT plan/option vocabulary ('direct plan', 'daily idcw')."""
    return _is_plan_run(_tokens_of(segment))


def _base_name(scheme_name: str) -> str:
    """The underlying fund name, with a TRAILING plan/option suffix stripped.

    'Parag Parikh Flexi Cap Fund - Direct Plan - Growth' -> 'parag parikh flexi cap fund'
    'HDFC Balanced Advantage Fund - IDCW Plan - Direct Plan' -> 'hdfc balanced advantage fund'
    'Reliance Fixed Horizon Fund XXX- Series 1 -Direct Plan- Growth'
        -> 'reliance fixed horizon fund xxx series 1'      (Series 1 is NOT Series 2)

    Only TRAILING segments are dropped, and only when a segment is made ENTIRELY of plan/option
    vocabulary. Cutting at the FIRST delimiter instead — which is what this did — merged 822
    genuinely different funds into one "plan family": every FMP series, and LIC's monthly vs
    half-yearly ULIS. resolve_fund then offered one of them as "another plan of the same fund",
    which is the exact different-funds-must-refuse rule this module exists to enforce. (BUGS M10.)
    """
    text = _RENAME_PAREN_RE.sub(" ", _IDCW_PHRASE_RE.sub(" idcw ", scheme_name.lower()))
    segments = [s for s in (s.strip() for s in re.split(r"[-–]", text)) if s]
    # Take the trailing RUN of pure-vocabulary segments as one unit, then decide once. Judging each
    # segment alone stops at "- Half Yearly -" (a frequency with no plan word of its own) and leaves
    # the "- Direct Plan -" in front of it stranded in the key, which splits one fund's plans apart.
    cut = len(segments)
    while cut > 0 and all(t in _PLAN_SEGMENT_WORDS for t in _tokens_of(segments[cut - 1])):
        cut -= 1
    if cut > 0 and _is_plan_run(_tokens_of(" ".join(segments[cut:]))):
        segments = segments[:cut]
    # The same discipline at WORD level, for names that inline the plan with no delimiter at all
    # ("SBI Large Cap Fund Direct Plan IDCW"). Trailing run only, same guard — so "HDFC Growth
    # Opportunities Fund" keeps its "Growth".
    tokens = _tokens_of(" ".join(segments))
    cut = len(tokens)
    while cut > 1 and tokens[cut - 1] in _PLAN_SEGMENT_WORDS:
        cut -= 1
    if _is_plan_run(tokens[cut:]):
        tokens = tokens[:cut]
    return " ".join(tokens)


def _plan_of(scheme_name: str) -> tuple[str | None, str | None]:
    """('Direct'|'Regular'|None, 'Growth'|'IDCW'|None) from a scheme name.

    Read from the END of the name rather than by scanning the whole of it for a substring. AMFI
    writes "<fund name> - <plan> - <option>", so the plan/option words that MEAN something are the
    trailing ones, and a whole-name scan cannot tell them from the same words appearing in the
    fund's own name. It mislabelled 14 live schemes: "Kotak Dividend Yield Fund - Direct - Growth"
    came back as IDCW because the FUND is called "Dividend Yield" — which also broke
    _canonical_score's Direct-Growth default for that fund, and stored the wrong `option` in
    fund_details. (BUGS M13.)
    """
    tokens = _tokens_of(scheme_name)
    plan = next((_PLAN_TOKENS[t] for t in reversed(tokens) if t in _PLAN_TOKENS), None)
    option = next((_OPTION_TOKENS[t] for t in reversed(tokens) if t in _OPTION_TOKENS), None)
    return plan, option


def _plan_words_in(text: str) -> frozenset[str]:
    """The plan/option vocabulary the USER actually typed ('regular', 'idcw', …)."""
    return frozenset(t for t in _tokens_of(text) if t in _PLAN_OPTION_WORDS)


def _plan_affinity(scheme_name: str, wanted: frozenset[str]) -> int:
    """How many of the plan words the user typed this scheme's name actually carries.

    The discriminating power comes from the DIFFERENCE between the candidates, which is what makes
    this safe to apply unconditionally. For "ICICI Prudential Regular Savings Fund" every plan of
    the fund carries "regular" (it is part of the fund's NAME), so they all score alike and the
    Direct-Growth default still decides. For "… - Regular Plan - Growth" only the Regular plan
    carries it, so that plan wins — which is the whole point, because the user named it. (BUGS C6.)
    """
    if not wanted:
        return 0
    return len(wanted & frozenset(_tokens_of(scheme_name)))


def _canonical_score(scheme_name: str) -> tuple[int, int]:
    """Rank a plan for the default pick: Direct beats Regular, Growth beats IDCW.

    Direct-Growth is the lowest-cost, no-payout share class — the sensible default to QUOTE, with
    the others offered alongside. Higher tuple sorts first.
    """
    plan, option = _plan_of(scheme_name)
    return (1 if plan == "Direct" else 0, 1 if option == "Growth" else 0)


# In-process AMFI index cache, keyed by date so it refreshes once a day and never mid-session.
_amfi_cache: dict[str, list[dict]] = {}


def _parse_navall(text: str) -> list[dict[str, Any]]:
    """Parse AMFI's NAVAll.txt into [{schemeCode, schemeName, nav, date}].

    The file is `Code;ISIN;ISIN;Name;NAV;Date` data rows interleaved with category headers and AMC
    names (which have no semicolons, or a non-numeric first field) — those are skipped.
    """
    rows: list[dict] = []
    for line in text.splitlines():
        parts = line.split(";")
        if len(parts) < 6 or not parts[0].strip().isdigit():
            continue
        rows.append({"schemeCode": int(parts[0].strip()),
                     "schemeName": parts[3].strip(),
                     "nav": parts[4].strip(),
                     "date": parts[5].strip()})
    return rows


def _amfi_index() -> list[dict[str, Any]]:
    """The full AMFI scheme list, fetched once per process per day. [] on any failure."""
    key = dt.date.today().isoformat()
    if key in _amfi_cache:
        return _amfi_cache[key]
    try:
        text = requests.get(_AMFI_NAV_URL, headers=_UA, timeout=25, allow_redirects=True).text
        rows = _parse_navall(text)
    except Exception:
        rows = []
    if rows:                                       # only cache a good fetch; retry next call otherwise
        _amfi_cache[key] = rows
    return rows


def _mfapi_search(query: str) -> list[dict[str, Any]]:
    try:
        results = requests.get(_SEARCH_URL, params={"q": query}, headers=_UA, timeout=10).json()
    except Exception:
        return []
    return results if isinstance(results, list) else []


def _norm(text: str) -> str:
    """Lowercase, alphanumerics only — so 'Blue Chip' and 'bluechip' compare equal."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _significant_tokens(query: str) -> list[str]:
    """The query words worth matching on: not fund-name boilerplate, and either 3+ chars or a
    number. Numbers matter — '50' / '100' / '250' distinguish the many otherwise-identical index
    funds (Nifty 50 vs Nifty Next 50 vs Nifty 100)."""
    stop = set(_NOISE_WORDS) | {"fund", "mutual", "the"}
    out = []
    for t in re.split(r"[\s\-–()]+", (query or "").lower()):
        if t in stop:
            continue
        if len(t) >= 3 or t.isdigit():
            out.append(t)
    return out


_MAX_WORD_RUN = 4         # longest run of adjacent words we bother concatenating


def _name_keys(name: str) -> set[str]:
    """Every whole word in the name, PLUS runs of adjacent words concatenated.

    The concatenations are what let "bluechip" match "Blue Chip" without also letting "uti" match
    "distribution": a query token still has to line up with word BOUNDARIES, it just doesn't have
    to agree with whatever spacing the AMC chose.
    """
    words = _tokens_of(name)
    keys = set(words)
    for i in range(len(words)):
        joined = words[i]
        for j in range(i + 1, min(i + _MAX_WORD_RUN, len(words))):
            joined += words[j]
            keys.add(joined)
    return keys


def _exact_hits(name: str, tokens: list[str]) -> int:
    """How many query tokens line up with WORD BOUNDARIES in the name (see _name_keys).

    This is what tells apart 'quant' (the AMC) from 'quantum' (a different AMC), and 'Midcap' from
    'Large & Mid Cap' — a substring test conflates them and manufactures false ambiguity, which is
    exactly the resolve.py '_accept()' lesson: a lexical near-miss is not a match.
    """
    keys = _name_keys(name)
    return sum(1 for t in tokens if t in keys)


def search_funds(query: str, limit: int = 25) -> list[dict[str, Any]]:
    """Scheme hits [{schemeCode, schemeName, ...}] for `query`, most-relevant first.

    Searches the COMPLETE AMFI index by requiring every significant query token to appear in the
    scheme name (space-insensitively, so "bluechip" matches "Blue Chip") — precise AND complete,
    unlike mfapi's own /search which silently omits many funds. Falls back to mfapi /search only
    when the AMFI dump can't be fetched, so the feature still limps on if AMFI is down.
    """
    tokens = _significant_tokens(query)
    index = _amfi_index()
    if index and tokens:
        hits = [h for h in index if all(t in _norm(h.get("schemeName", "")) for t in tokens)]
        # Word-boundary matches first, then shorter names ("SBI Blue Chip Fund" over "… Fund of
        # Funds"). The substring filter above is a deliberately loose RECALL step — without this
        # ordering, substring noise could push the real matches past `limit` and out of sight.
        hits.sort(key=lambda h: (-_exact_hits(h.get("schemeName", ""), tokens),
                                 len(h.get("schemeName", ""))))
        if hits:
            return hits[:limit]

    # AMFI unavailable (or nothing matched there) — degrade to mfapi's weaker search.
    hits = _mfapi_search(query)
    if tokens and hits:
        filtered = [h for h in hits if all(t in _norm(h.get("schemeName", "")) for t in tokens)]
        hits = filtered or []                     # noise the user didn't ask for is worse than none
    return hits[:limit]


def _group_by_fund(hits: list[dict]) -> dict[str, list[dict]]:
    """Group raw hits by their underlying fund base name, preserving order."""
    groups: dict[str, list[dict]] = {}
    for h in hits:
        name = h.get("schemeName") or ""
        code = h.get("schemeCode")
        if not name or code is None:
            continue
        groups.setdefault(_base_name(name), []).append(h)
    return groups


def resolve_fund(query: str) -> dict[str, Any] | None:
    """Resolve `query` to a single canonical scheme, or signal ambiguity. None if nothing matches.

    Returns one of:
      * {"amfi_code", "scheme_name", "plan", "option", "alternatives": [...] , "plan_note"}
            a single resolved scheme (the Direct-Growth default when several plans of ONE fund
            match). `alternatives` lists the other plans so the tool can offer them.
      * {"ambiguous": True, "candidates": [{"scheme_name","amfi_code"}...]}
            several DIFFERENT funds match — the tool must ask, never pick.
      * None — nothing matched.
    """
    raw = (query or "").strip()
    if not raw:
        return None

    # An explicit scheme code (bare digits, or an MF: symbol) pins the plan — resolve it directly.
    code = amfi_code_from_symbol(raw) or (raw if raw.isdigit() else None)
    if code:
        return {"amfi_code": str(code), "scheme_name": None, "plan": None, "option": None,
                "alternatives": [], "plan_note": None}

    tokens = _significant_tokens(raw)
    groups = _group_by_fund(search_funds(raw))
    if not groups:
        return None

    # Score each underlying FUND by how many query tokens are whole words in it (best plan wins the
    # score), then pick the fund(s) that match the query BEST. A shorter name breaks ties so
    # "UTI Nifty 50 Index" beats "UTI Nifty 50 Index Fund of Funds" on an equal token match.
    def fund_score(hits: list[dict]) -> int:
        return max((_exact_hits(h.get("schemeName", ""), tokens) for h in hits), default=0)

    ranked = sorted(groups.items(),
                    key=lambda kv: (-fund_score(kv[1]), len(kv[0])))    # best score, shortest name
    top_score = fund_score(ranked[0][1])
    if top_score == 0:
        # NOTHING lined up with a word boundary — every "hit" is substring noise from the loose
        # recall filter in search_funds. Letting a zero-score tie fall through to the ambiguity
        # branch below told the model to ask the user to choose between unrelated funds: "UTI AMC"
        # came back as three Sundaram schemes, matched inside "distrib-UTI-on". A non-match is a
        # non-match, and saying so lets the caller fall back to the STOCK resolver. (BUGS H5.)
        return None
    at_top = [kv for kv in ranked if fund_score(kv[1]) == top_score]

    # Genuinely ambiguous only when MORE THAN ONE distinct fund matches the query equally well
    # (e.g. "ICICI Prudential Bluechip" → the India fund AND the US Bluechip Equity fund, both a
    # full token match). One clear best → resolve it. This is the accept-vs-refuse split from
    # resolve.py, applied to funds.
    if len(at_top) > 1:
        candidates = []
        for _base, hits in at_top[:8]:
            best = max(hits, key=lambda h: _canonical_score(h.get("schemeName", "")))
            candidates.append({"scheme_name": best.get("schemeName"),
                               "amfi_code": str(best.get("schemeCode"))})
        return {"ambiguous": True, "candidates": candidates}

    # One clear best fund. If the user NAMED a plan, that pins the choice; otherwise the
    # Direct-Growth default decides. The plan the user typed used to be stripped as a noise word
    # before matching and then overridden here, so asking by a fund's exact full Regular-plan name
    # was answered with the DIRECT plan's NAV and CAGRs — ~0.9pp/yr overstated, and precisely the
    # "quoting one plan's number while the user holds the other" this module opens by warning
    # about. (BUGS C6.)
    hits = at_top[0][1]
    wanted = _plan_words_in(raw)
    hits_sorted = sorted(hits,
                         key=lambda h: (_plan_affinity(h.get("schemeName", ""), wanted),
                                        _canonical_score(h.get("schemeName", ""))),
                         reverse=True)
    chosen = hits_sorted[0]
    plan, option = _plan_of(chosen.get("schemeName", ""))
    pinned = bool(wanted) and _plan_affinity(chosen.get("schemeName", ""), wanted) > 0
    alternatives = [{"scheme_name": h.get("schemeName"), "amfi_code": str(h.get("schemeCode"))}
                    for h in hits_sorted[1:]]
    note = None
    if alternatives:
        note = (f"Figures are for the {plan or ''}-{option or ''} plan ({chosen.get('schemeName')}). "
                + ("This is the plan the user asked for. " if pinned else "")
                + f"{len(alternatives)} other plan(s) of the same fund exist (Regular/IDCW variants "
                "return differently after expenses) — "
                + ("state which plan these figures are for." if pinned
                   else "offer to switch if the user holds another."))
    return {"amfi_code": str(chosen.get("schemeCode")), "scheme_name": chosen.get("schemeName"),
            "plan": plan, "option": option, "alternatives": alternatives, "plan_note": note}


def suggest_schemes(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """[{symbol, scheme_name, plan, option, other_plans}] for a picker — one row per FUND.

    The typeahead half of this module (backs GET /symbols/search). It exists because the fund box
    is where free text hurts most: `db.portfolio.canonical_symbol` REFUSES an ambiguous fund name
    rather than storing the wrong scheme, so "hdfc mutual fund" is a dead end no amount of retyping
    fixes — while a picker hands back the exact AMFI code, which never asks.

    One row per underlying fund, not per scheme: a raw `search_funds` for "parag parikh" is four
    near-identical lines (Direct/Regular × Growth/IDCW) that push every OTHER fund off the list.
    The row shown is the plan `resolve_fund` would pick — the plan the user typed if they typed
    one, else the Direct-Growth default — and `other_plans` counts what is behind it, because
    Direct-vs-Regular is real money and a picker that hides the choice is the silent
    misinformation this module opens by warning about.
    """
    if not (query or "").strip():
        return []
    tokens = _significant_tokens(query)
    if not tokens:
        return []
    # Deep enough that grouping has material to work with: at ~4 plans per fund, `limit` funds
    # need several times `limit` raw schemes before the tail of the list is anything but plans.
    groups = _group_by_fund(search_funds(query, limit=max(60, limit * 12)))
    if not groups:
        return []

    wanted = _plan_words_in(query)

    def fund_score(hits: list[dict]) -> int:
        return max((_exact_hits(h.get("schemeName", ""), tokens) for h in hits), default=0)

    out: list[dict[str, Any]] = []
    for _base, hits in sorted(groups.items(), key=lambda kv: (-fund_score(kv[1]), len(kv[0]))):
        if fund_score(hits) == 0:
            continue        # substring noise from search_funds' loose recall step — see BUGS H5
        best = max(hits, key=lambda h: (_plan_affinity(h.get("schemeName", ""), wanted),
                                        _canonical_score(h.get("schemeName", ""))))
        plan, option = _plan_of(best.get("schemeName", ""))
        out.append({"symbol": symbol_for_code(best.get("schemeCode")),
                    "scheme_name": best.get("schemeName"),
                    "plan": plan, "option": option, "other_plans": len(hits) - 1})
        if len(out) >= limit:
            break
    return out


def fetch_scheme(amfi_code: str) -> dict[str, Any] | None:
    """Full scheme record from mfapi.in: {meta, data:[{date,nav}...]}. None on failure.

    `data` is newest-first, daily (business days), NAV as a string. Used by ingest_funds.
    """
    try:
        r = requests.get(f"{_SCHEME_URL}/{amfi_code}", headers=_UA, timeout=15).json()
    except Exception:
        return None
    if not isinstance(r, dict) or r.get("status") != "SUCCESS" or not r.get("data"):
        return None
    return r

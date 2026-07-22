"""Symbol resolution — map a company NAME or ticker to a canonical symbol.

Users type "Tata Steel", "ARC Finance", "Zomato" — the tools need a symbol. This uses
Screener.in's free search API (no key) to resolve:
  - plain names          "Tata Steel"  -> TATASTEEL
  - renamed companies    "Zomato"      -> ETERNAL   (Eternal Ltd)
  - BSE-only stocks      "ARC Finance" -> 540135     (its BSE code)

The canonical symbol flows into the existing tools unchanged: price fetch already tries
`.NS` then `.BO` (so a BSE numeric code works), Screener uses the slug, and news uses the
resolved company name. Best-effort: any failure falls back to the normalized input.

**Retired tickers.** A rename or demerger can delete a ticker outright: after the Oct-2025
demerger TATAMOTORS trades nowhere, yfinance 404s `.NS` and `.BO`, AND Screener's search for
the dead string returns [] (there is no company by that name any more) — so live resolution
cannot save it and every tool dead-ends on "no data". `_RETIRED` maps those few dead strings
to the listing(s) that replaced them: one successor resolves silently, several (a demerger)
are surfaced so the model can ask WHICH before it fetches anything.
"""

from __future__ import annotations

import difflib
import re
from functools import lru_cache

import requests

from db.client import get_instrument_id, get_supabase

_SEARCH_URL = "https://www.screener.in/api/company/search/"
_UA = {"User-Agent": "Mozilla/5.0 (compatible; StockAI/1.0)"}
_NAMES: dict[str, str] = {}   # canonical symbol -> company name (used for news queries)

# Tickers that no longer trade, and what replaced them. Keep this SMALL — it exists only for
# corporate actions live search cannot resolve (the old name is gone from Screener's index).
# A rename Screener still resolves (ZOMATO -> ETERNAL) does NOT belong here.
_RETIRED: dict[str, dict] = {
    "TATAMOTORS": {
        "successors": ["TMPV", "TMCV"],
        "reason": (
            "Tata Motors demerged (Oct 2025) and the TATAMOTORS ticker was retired: "
            "TMPV = Tata Motors Passenger Vehicles Ltd (cars/EVs, incl. JLR), "
            "TMCV = Tata Motors Ltd (trucks/buses, the commercial-vehicle business)."
        ),
    },
}


# Screener keeps a ghost page for a company that merged away, marked in the NAME itself
# ("Mindtree Ltd(Merged)"). Its search happily returns it, and the ticker is dead on yfinance.
_DEAD_MARKERS = ("MERGED", "DELISTED", "DEMERGED", "SUSPENDED")
_MERGED: dict[str, dict] = {}   # symbol -> retirement record, discovered live during resolution

_MATCH_RATIO = 0.80   # typo tolerance: "INFOSIS" ~ "INFOSYS" is 0.86


def _normalize(query: str) -> str:
    s = query.strip().upper()
    for suffix in (".NS", ".BO"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return s.strip()


def _slug(url: str) -> str:
    """Screener company URL -> slug: '/company/TATASTEEL/consolidated/' -> 'TATASTEEL'."""
    segs = [p for p in url.split("/") if p]
    return (segs[1] if len(segs) >= 2 and segs[0] == "company" else segs[-1]) if segs else ""


def _tokens(s: str) -> list[str]:
    return re.findall(r"[A-Z0-9]+", s.upper())


def _core(name: str) -> str:
    """'Tata Steel Ltd' -> 'TATASTEEL' — a company name reduced to ticker shape."""
    stripped = [t for t in _tokens(name) if t not in ("LTD", "LIMITED")]
    return "".join(stripped)


def _dead_marker(name: str) -> str | None:
    """'Mindtree Ltd(Merged)' -> 'MERGED'. The name is Screener's own tombstone."""
    inside = re.findall(r"\(([^)]*)\)", name.upper())
    return next((m for m in _DEAD_MARKERS for tag in inside if m in tag), None)


def _is_stock(name: str) -> bool:
    """Is this an analysable company, or just another line item under the same name?

    Screener's search mixes in things that are NOT separate companies: the issuer's ETFs
    ("HDFC Nifty 50 ETF"), the defunct DVR class ("Tata Motors-DVR"), and partly-paid lines
    of the very same stock ("Tata Steel Ltd Partly Paid Up"). Offering those as "which did
    you mean?" options is noise — and worse, it makes an unambiguous name look ambiguous.
    """
    t = set(_tokens(name))
    return not (t & {"ETF", "DVR"}) and not {"PARTLY", "PAID"} <= t


def _anchored(query: str, name: str) -> bool:
    """Is `name` a *lexically plausible* match for `query`, or just fuzzy noise?

    Screener's search is a substring/trigram match, so a short ticker can land on a company
    with nothing to do with it — "LTI" matches "MU-LTI Commodity Exchange" and would silently
    answer about MCX. Requiring each query token to START a token of the company name (or the
    ticker to prefix the name reduced to ticker shape) kills that class outright.
    """
    q_tokens, n_tokens = _tokens(query), _tokens(name)
    if not q_tokens:
        return False
    if all(any(n == q or (len(q) >= 3 and n.startswith(q)) for n in n_tokens) for q in q_tokens):
        return True
    return _core(name).startswith("".join(q_tokens))   # "TATAMOTORS" -> "Tata Motors Ltd"


@lru_cache(maxsize=256)
def _page_mentions(slug: str, probe: str) -> bool:
    """Does Screener's company page name-drop `probe` (evidence of a real succession)?

    The last line of defence for a rename, where query and successor share NO letters:
    ETERNAL's page says "Zomato", HDFCBANK's says "HDFC" — but MCX's page never says "LTI".
    That single fact is what separates a genuine rename from a fuzzy mismatch, so it is worth
    one cached HTTP GET on the rare cold query that gets this far.
    """
    try:
        html = requests.get(
            f"https://www.screener.in/company/{slug}/", headers=_UA, timeout=15).text
    except Exception:
        return False
    text = re.sub(r"<[^>]+>", " ", html).upper()
    probes = [t for t in _tokens(probe) if len(t) >= 3 and t not in ("LTD", "LIMITED")]
    return bool(probes) and all(re.search(rf"\b{re.escape(t)}\b", text) for t in probes)


def _accept(query: str, slug: str, name: str) -> bool:
    """Trust Screener's top hit only on real evidence — never on a fuzzy coincidence."""
    norm = _normalize(query)
    if slug == norm or _anchored(norm, name):
        return True
    if difflib.SequenceMatcher(None, "".join(_tokens(norm)), _core(name)).ratio() >= _MATCH_RATIO:
        return True                       # typo: "INFOSIS" -> Infosys Ltd
    return _page_mentions(slug, norm)     # rename: "ZOMATO" -> Eternal Ltd


def retired_ticker(symbol: str) -> dict | None:
    """The retirement record for `symbol` if its ticker no longer trades, else None.

    Two sources, and neither can be answered by fetching harder:
      - `_RETIRED`  — a curated demerger, several successors, so the user must pick.
      - `_MERGED`   — discovered live from Screener's tombstone name ("Mindtree Ltd(Merged)")
                      during resolution; no successors, so the user must name the survivor.
    A record with exactly ONE successor never appears here: `resolve_symbol` already swapped
    it in silently, so there is nothing left to ask about.
    """
    norm = _normalize(symbol)
    rec = _RETIRED.get(norm) or _MERGED.get(norm)
    return rec if rec and len(rec["successors"]) != 1 else None


@lru_cache(maxsize=512)
def _has_cached_prices(symbol: str) -> bool:
    """Does this cached instrument actually hold candles?

    A retired ticker can leave an instrument row behind with ZERO price rows (TATAMOTORS did).
    Trusting the mere existence of that row is what let a dead ticker skip resolution entirely,
    so the fast path requires real data. A miss only costs one Screener call.
    """
    instrument_id = get_instrument_id(symbol)
    if instrument_id is None:
        return False
    try:
        rows = (get_supabase().table("price_history").select("date")
                .eq("instrument_id", instrument_id).limit(1).execute().data)
    except Exception:
        return True    # DB hiccup — don't punish a known symbol with a needless re-resolve
    return bool(rows)


@lru_cache(maxsize=1024)
def _search(query: str) -> tuple[tuple[str, str], ...]:
    """Screener search -> ((slug, name), …). Cached, so resolution and the ambiguity check
    below share ONE network call per query."""
    try:
        results = requests.get(
            _SEARCH_URL, params={"q": query}, headers=_UA, timeout=10).json()
    except Exception:
        return ()
    hits = ((_slug(r.get("url", "")).upper(), r.get("name") or "") for r in results)
    return tuple((slug, name) for slug, name in hits if slug)


def ambiguous_matches(query: str) -> list[dict] | None:
    """Several LIVE listings match this name — the caller must ask which, not guess.

    A demerger leaves a family of same-prefix listings (Vedanta -> VEDL / VAML / VEDPOWER /
    VOGL / VISL), and Screener's ranking does NOT put the parent first — taking hit #1 would
    answer confidently about the wrong company. That is the one failure mode worse than a
    dead end, so ambiguity is surfaced instead of resolved.

    Returns None when the query is NOT ambiguous: an exact ticker ("VEDL"), a cached symbol,
    a retired ticker (`retired_ticker` reports that instead), or a single plausible match.
    """
    norm = _normalize(query)
    if not norm or norm in _RETIRED or _has_cached_prices(norm):
        return None

    q_tokens = _tokens(norm)
    live = [(s, n) for s, n in _search(query) if not _dead_marker(n) and _is_stock(n)]
    if any(s == norm for s, _ in live):        # user gave a real ticker — nothing to ask
        return None

    # An EXACT token match outranks a mere prefix match, so "Infosys" doesn't drag in
    # "HCL Infosystems". Only if the exact tier is itself crowded is the query ambiguous.
    exact = [(s, n) for s, n in live if all(q in _tokens(n) for q in q_tokens)]
    hits = exact or [(s, n) for s, n in live if _anchored(norm, n)]
    if len(hits) < 2:
        return None

    hits.sort(key=lambda h: _core(h[1]) != "".join(q_tokens))   # exact company name first
    return [{"symbol": s, "name": n} for s, n in hits[:6]]


@lru_cache(maxsize=1024)
def resolve_symbol(query: str) -> str:
    """Return the canonical symbol for a name/ticker query (best-effort).

    Retired tickers resolve first (a lone successor silently replaces the dead string; a
    demerger is left alone for `retired_ticker` to surface). Fast path: a cached instrument
    that HOLDS PRICE DATA is trusted as-is (no API call). Otherwise Screener search resolves
    the query; on any failure, fall back to the normalized input so existing NSE-ticker
    behaviour is never worse than before.

    Ambiguity is NOT decided here (a str can't say "several"): tools call `ambiguous_matches`
    alongside this and ask the user before trusting the symbol it returns.
    """
    norm = _normalize(query)
    if not norm:
        return norm
    if (rec := _RETIRED.get(norm)):
        return rec["successors"][0] if len(rec["successors"]) == 1 else norm
    if _has_cached_prices(norm):   # already known AND real — trust it, skip the API
        return norm
    results = _search(query)
    if not results:
        return norm
    # Prefer the first hit that is an actual company, so a query can never resolve to the
    # issuer's ETF just because Screener ranked it first.
    slug, name = next(((s, n) for s, n in results if _is_stock(n)), results[0])

    if (marker := _dead_marker(name)):
        # Screener's own tombstone. Handing this slug back would send a dead ticker to yfinance
        # and dead-end on "no data"; record it so the tools can say WHY and ask for the survivor.
        _MERGED[norm] = {
            "successors": [],
            "reason": (f"Screener lists this company as \"{name}\" — the {marker.lower()} "
                       f"listing no longer trades under this ticker."),
        }
        return norm
    if not _accept(query, slug, name):
        return norm    # fuzzy noise (LTI -> MCX). Better a clean "no data" than the wrong company.

    if name:
        _NAMES[slug] = name
    return slug


def resolved_name(symbol: str) -> str | None:
    """Company name captured during resolution (for building better news queries)."""
    return _NAMES.get(symbol.upper())

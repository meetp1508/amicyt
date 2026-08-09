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
import time
from functools import lru_cache

import requests

from db.client import get_instrument_id, get_supabase, is_stock, select_all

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


# Dropped from both sides of every lexical comparison. "AND" is here because a registered name
# writes it as "&" ("Larsen & Toubro Ltd") while a person types the word — see _and_variant.
_IGNORED_TOKENS = ("LTD", "LIMITED", "AND")


def _core(name: str) -> str:
    """'Tata Steel Ltd' -> 'TATASTEEL' — a company name reduced to ticker shape."""
    stripped = [t for t in _tokens(name) if t not in _IGNORED_TOKENS]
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
    q_tokens = [t for t in _tokens(query) if t not in _IGNORED_TOKENS]
    n_tokens = _tokens(name)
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


def _and_variant(query: str) -> str | None:
    """'Larsen and Toubro' <-> 'Larsen & Toubro', or None if the query has neither form."""
    if re.search(r"\bAND\b", query, re.I):
        return re.sub(r"\s*\bAND\b\s*", " & ", query, flags=re.I).strip()
    if "&" in query:
        return re.sub(r"\s*&\s*", " and ", query).strip()
    return None


def _search_variants(query: str) -> tuple[tuple[str, str], ...]:
    """Screener search, retried once with 'and' <-> '&' swapped when the first try finds nothing.

    Screener's search is a literal substring match over registered names, and it returns ZERO hits
    for "Larsen and Toubro" — the company is registered as *Larsen & Toubro Ltd*. With no variant
    to fall back on, every tool answered "no data" for India's largest engineering conglomerate
    asked by the name people actually say, and neither documented recovery could help: the
    retry-with-the-full-company-name hint was already satisfied, and the prompt rightly forbids the
    model substituting LT from memory. (Screener happens to index "Mahindra and Mahindra", which is
    why this looked like it worked.)

    Cheap and safe: one extra cached call only on a total miss, and _accept() still has to approve
    whatever the variant drags back. (BUGS H8.)
    """
    if (hits := _search(query)):
        return hits
    variant = _and_variant(query)
    return _search(variant) if variant else ()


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
    live = [(s, n) for s, n in _search_variants(query) if not _dead_marker(n) and _is_stock(n)]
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
    results = _search_variants(query)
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
        remember_name(slug, name)
    return slug


def resolved_name(symbol: str) -> str | None:
    """Company name captured during resolution (for building better news queries)."""
    return _NAMES.get(symbol.upper())


_NAME_MISSES: set[str] = set()   # symbols known to have no stored name — see remember_name


def remember_name(symbol: str, name: str | None) -> None:
    """Record a name learned anywhere, so `company_name` stops missing on that symbol.

    Every write to the positive cache goes through here, and every one of them clears the negative
    cache entry. That pairing is the fix: `company_name` used to be @lru_cache'd over a function
    that returns None on a miss, so a symbol asked about BEFORE its name was known kept coming back
    nameless for the life of the process — on the long-running server this was built for. The field
    it was silently dropping is the only one that can reveal a mis-resolution when every other
    field succeeds. (BUGS M11.)
    """
    norm = _normalize(symbol)
    if norm and name:
        _NAMES[norm] = name
        _NAME_MISSES.discard(norm)


def company_name(symbol: str) -> str | None:
    """The registered company name for a canonical symbol, or None if we don't know it.

    `resolved_name` only knows a symbol this PROCESS resolved live; a symbol that took the
    cached fast path (`_has_cached_prices`) never touched Screener, so its name is missing
    exactly when the process has been up a while. So fall back to `instruments.name`, filled by
    `ingest_symbol` at first fetch and by `data_pipeline.backfill_names` for everything older.

    Reads only — never the network. See `backfill_name` for why that rule is load-bearing.

    Why this exists at all: a wrong-but-real ticker returns a perfectly HEALTHY payload, so
    neither the symbol nor the presence of data can reveal a mis-resolution — asked about
    "SBI Funds" and answered with SBIN, every field looks right. The company name is the one
    field that can show it, which is why the tool payloads carry it and the prompt requires
    the model to check it before quoting a single figure.

    Misses are cached too (one DB read per unnamed symbol per process, not per tool call), but in a
    SEPARATE set that `remember_name` clears — so a name that arrives later is picked up at once.
    """
    norm = _normalize(symbol)
    if not norm:
        return None
    if (name := _NAMES.get(norm)):
        return name
    if norm in _NAME_MISSES:
        return None
    if (name := _name_from_db(norm)):
        remember_name(norm, name)
        return name
    _NAME_MISSES.add(norm)
    return None


def backfill_name(symbol: str) -> str | None:
    """Look the name up from Screener and persist it. NOT for the request path.

    `company_name` deliberately never reaches the network: it runs on every tool result, and an
    extra Screener call per call is how you get rate-limited — which then breaks the *price*
    repair path that shares this host, several tools away from anything to do with names.
    (That is exactly what a first cut of this did: the whole suite went red at
    `screener.parse_quote`, nowhere near resolve.py.)

    So names are filled in out of band — here, by `data_pipeline.backfill_names` and by
    `ingest_symbol` at first fetch — and the request path only ever reads what is already stored.
    Matched by EXACT slug: a fuzzy hit would put the wrong company name on a right symbol, which
    is worse than having none at all, since the model is told to trust this field.
    """
    norm = _normalize(symbol)
    name = next((n for s, n in _search(norm) if s == norm), None)
    if name:
        remember_name(norm, name)
        _persist_name(norm, name)
    return name


def _name_from_db(symbol: str) -> str | None:
    try:
        rows = (get_supabase().table("instruments").select("name")
                .eq("symbol", symbol).limit(1).execute().data)
    except Exception:
        return None                      # never fail a tool call over a cosmetic field
    return (rows[0].get("name") if rows else None) or None


def _persist_name(symbol: str, name: str) -> None:
    """Best-effort write-back. `instruments` is a public cache table (no RLS), same as prices."""
    try:
        get_supabase().table("instruments").update({"name": name}).eq("symbol", symbol).execute()
    except Exception:
        pass


# --------------------------------------------------------------------------- typeahead
# Backs GET /symbols/search, which turns the Portfolio and alert-rule symbol boxes into pickers.
# Nobody remembers that Bajaj Finserv is BAJAJFINSV or that ARC Finance only has a BSE code, so a
# free-text box means the user guesses and the guess is stored: canonical_symbol() falls back to
# the normalized input, so "SBI BLUECHIP FUND" becomes a holding that matches nothing anywhere.
#
# Same two sources as resolution, in the same order — cached `instruments` rows, then Screener —
# so a suggestion is never a name this system made up. And the same two exclusions, because a
# suggestion is an invitation to store the thing: `_is_stock` drops ETFs / the DVR class /
# partly-paid lines, and `_dead_marker` drops the tombstones (offering "Mindtree Ltd(Merged)"
# would hand the user a ticker that dead-ends in every tool).

_SUGGEST_MIN_CHARS = 2          # one letter matches half the exchange — not a suggestion
_SUGGEST_INDEX_TTL = 600.0      # seconds; the cached-instruments snapshot is a convenience, not
                                # a source of truth, so a 10-minute-stale one costs nothing
_SUGGEST_BUDGET = 40            # live Screener searches allowed per _SUGGEST_WINDOW
_SUGGEST_WINDOW = 60.0

_index_cache: dict = {"at": 0.0, "rows": ()}
_search_spend: list[float] = []
_searched: set[str] = set()     # queries this process has already put on the wire


def _instrument_index() -> tuple[tuple[str, str], ...]:
    """((symbol, name), …) for every cached STOCK. Refreshed at most every _SUGGEST_INDEX_TTL.

    `is_stock` rather than a denylist, so indices and mutual funds stay out of a STOCK picker
    for free — the allowlist lesson in CLAUDE.md. `select_all` because `instruments` is exactly
    the read the 1000-row cap silently truncates.
    """
    now = time.monotonic()
    if _index_cache["rows"] and now - float(_index_cache["at"]) < _SUGGEST_INDEX_TTL:
        return _index_cache["rows"]          # type: ignore[return-value]
    try:
        rows = select_all(get_supabase().table("instruments")
                          .select("symbol,name,instrument_type"))
    except Exception:
        return _index_cache["rows"]          # type: ignore[return-value]
    index = tuple((r["symbol"], r.get("name") or "") for r in rows
                  if r.get("symbol") and is_stock(r))
    _index_cache.update(at=now, rows=index)
    return index


def _budget_ok() -> bool:
    """Is there room in the rolling Screener budget for one more live search?

    A typeahead is the one place in this repo that can fire a request per KEYSTROKE, and
    `company_name` already records what over-calling Screener costs: the host rate-limits, and
    the first thing that breaks is the unrelated price-repair fetch several tools away. So the
    budget is a hard ceiling — over it, suggestions quietly fall back to the cached instruments
    rather than the endpoint getting louder about it.
    """
    now = time.monotonic()
    _search_spend[:] = [t for t in _search_spend if now - t < _SUGGEST_WINDOW]
    if len(_search_spend) >= _SUGGEST_BUDGET:
        return False
    _search_spend.append(now)
    return True


def _search_for_suggest(query: str) -> tuple[tuple[str, str], ...]:
    """`_search`, but only spending budget on a query this process hasn't fetched before."""
    if query in _searched:
        return _search(query)                # _search's own lru_cache answers this for free
    if not _budget_ok():
        return ()
    if len(_searched) > 4096:                # a keystroke-driven set: bound it, don't grow forever
        _searched.clear()
    _searched.add(query)
    return _search(query)


def _prefix_anchored(q_tokens: list[str], name: str) -> bool:
    """Does every typed word PREFIX a word of this company's name? ('tata st' -> Tata Steel Ltd)

    `_anchored` deliberately refuses a short prefix (it needs 3+ chars, or an exact token) because
    it gates silent resolution. A typeahead is judged mid-word by definition, so the same idea is
    applied one notch looser here — and only to ORDER results the user then reads and picks from.
    """
    n_tokens = _tokens(name)
    return bool(q_tokens) and all(any(n.startswith(q) for n in n_tokens) for q in q_tokens)


def _suggest_rank(q_tokens: list[str], q_join: str, symbol: str, name: str) -> tuple[int, int]:
    """Sort key: how directly this hit answers what was typed, then shortest name.

    Deliberately NOT `_accept()`. That gate decides what to *resolve silently*, where a wrong
    guess is the worst outcome there is; here the user reads the company name and chooses, so a
    weak match is ranked last rather than hidden — and hiding it is what would make an
    abbreviation the anchor test is too strict for unfindable in the one place it is safe to
    show. Rank 3 is "Screener returned it and we can't see why": last, never dropped.
    """
    if symbol == q_join:
        return (0, len(name))
    if symbol.startswith(q_join):
        return (1, len(name))
    if _prefix_anchored(q_tokens, name) or _core(name).startswith(q_join):
        return (2, len(name))
    return (3, len(name))


def suggest_symbols(query: str, limit: int = 8) -> list[dict[str, str]]:
    """[{symbol, name}] for a partial company name or ticker — for a picker, not for resolution.

    Cache-first (zero network for anything already fetched), then one budgeted Screener search
    for the reach that matters: only ~100 companies are cached, and the point of the feature is
    the other few thousand.
    """
    q_tokens = [t for t in _tokens(_normalize(query)) if t not in _IGNORED_TOKENS]
    q_join = "".join(q_tokens)
    if len(q_join) < _SUGGEST_MIN_CHARS:
        return []

    hits: dict[str, str] = {}                 # symbol -> name, cached name wins over the live one
    for symbol, name in _instrument_index():
        sym = symbol.upper()
        if _suggest_rank(q_tokens, q_join, sym, name)[0] < 3:
            hits.setdefault(sym, name)

    try:
        live = _search_for_suggest(query.strip().lower())
    except Exception:
        live = ()
    for symbol, name in live:
        if not _is_stock(name) or _dead_marker(name):
            continue
        if not hits.get(symbol):
            hits[symbol] = name

    ranked = sorted(hits.items(), key=lambda kv: _suggest_rank(q_tokens, q_join, kv[0], kv[1]))
    return [{"symbol": s, "name": n} for s, n in ranked[:limit]]

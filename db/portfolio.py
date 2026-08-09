"""Per-user portfolio + preferences — the Phase-0 "Memory" pattern.

Backs the Portfolio panel in the Tailwind frontend and, more importantly, feeds
`build_memory_block()` into the system prompt so every answer is personalised (cost basis,
risk, horizon) with ZERO extra LLM calls. Personal data, so — exactly like db/chats.py —
everything goes through the service-role client (get_supabase_admin); RLS blocks the
publishable key from these tables. Every read/write is scoped by user_id (the login email).

**Risk tolerance and horizon are PER HOLDING, with the account row as the default.** They used to
live only in `user_context`, one pair for the whole book — but nobody buys every stock on the same
horizon: the same user holds a 5-year compounder and a swing trade, and a single "long-term (5y+)"
told the model to weight BOTH as long-term positions (BUGS.md M22). So `portfolio.risk_tolerance` /
`portfolio.horizon` carry this stock's own answer, `user_context` keeps the default for holdings
that don't state one, and `build_memory_block` labels which is which so the model never applies one
holding's horizon to another.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from db.client import get_supabase_admin

# Which user_context fields callers may set (whitelist guards against arbitrary columns).
_CONTEXT_FIELDS = ("risk_tolerance", "horizon", "goal", "notes")

# The stored vocabulary for risk/horizon, per-holding and account-default alike. Whitelisted
# because these strings are written verbatim into the system prompt: 'high'/'High'/'HIGH ' must not
# reach the model as three different risk tolerances, and free text there is an injection surface.
RISK_LEVELS = ("low", "medium", "high")
HORIZONS = ("short-term", "swing", "long-term (5y+)")

# Per-holding overrides of the account defaults (nullable => "use my default").
_HOLDING_PREFS = ("risk_tolerance", "horizon")
_HOLDING_COLS_LEGACY = "symbol,quantity,avg_buy_price,thesis,thesis_date,added_at"
_HOLDING_COLS = _HOLDING_COLS_LEGACY + "," + ",".join(_HOLDING_PREFS)


def clean_pref(field: str, value: Any) -> str | None:
    """Normalise a risk/horizon value to the stored vocabulary. '' / None => None (no preference).

    Raises ValueError on anything outside the vocabulary, which the API turns into a 400 — a
    preference the model can't interpret is worse than no preference at all.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    allowed = RISK_LEVELS if field == "risk_tolerance" else HORIZONS
    for option in allowed:
        if text.lower() == option.lower():
            return option
    raise ValueError(f"{field} must be one of: {', '.join(allowed)}")


def _thesis_month(thesis_date: Any) -> str:
    """' (recorded Mar 2026)' from an ISO timestamp, or '' if unparseable/absent."""
    if not thesis_date:
        return ""
    try:
        d = dt.datetime.fromisoformat(str(thesis_date).replace("Z", "+00:00"))
        return f" (recorded {d:%b %Y})"
    except (ValueError, TypeError):
        return ""


# --------------------------------------------------------------------------- holdings
def list_holdings(user_id: str) -> list[dict[str, Any]]:
    """This user's holdings, most-recently-added first.

    Degrades on an un-migrated DB: PostgREST rejects the WHOLE select when it doesn't recognise a
    column, so a database without `risk_tolerance`/`horizon` would 400 the entire Portfolio panel
    rather than lose two fields. Falls back to the columns that have always existed — the
    per-holding preferences are simply dark until `db/migrate_holding_prefs.py` is applied.
    """
    admin = get_supabase_admin()

    def _read(columns: str) -> list[dict[str, Any]]:
        return (admin.table("portfolio").select(columns)
                .eq("user_id", user_id)
                .order("added_at", desc=True).execute().data or [])

    try:
        return _read(_HOLDING_COLS)
    except Exception:
        return _read(_HOLDING_COLS_LEGACY)


def canonical_symbol(symbol: str) -> str:
    """Resolve whatever the user typed to the canonical ticker ('Tata Steel' -> 'TATASTEEL').

    Holdings are stored by symbol and joined against `market_scan` (alerts), `instruments` and the
    tools — all of which key on the canonical NSE ticker. This used to be a bare `.upper().strip()`,
    so typing the company name into the Portfolio form stored "TATA STEEL", which matched nothing:
    the row looked fine in the UI, but the autonomous monitor could never raise an alert on it and
    a later remove_holding("TATASTEEL") wouldn't find it.

    Best-effort — resolve_symbol falls back to the normalised input, so a symbol we can't resolve
    is still stored (just as it was before) rather than rejected.
    """
    raw = (symbol or "").strip()
    if not raw:
        return ""
    # v6 §4: a MUTUAL FUND is stored as 'MF:<amfi_code>', never run through the STOCK resolver
    # (which would send a fund name to Screener's company search and mangle it). An 'MF:' symbol or
    # a clear fund query resolves via resolve_fund; an ambiguous fund name is rejected so the user
    # picks, rather than a wrong scheme being stored silently.
    try:
        from data_pipeline import resolve_fund as rf
        if rf.amfi_code_from_symbol(raw) or rf.is_fund_query(raw):
            resolved = rf.resolve_fund(raw)
            if resolved and resolved.get("ambiguous"):
                raise ValueError(
                    "that fund name matches several schemes — add it by its exact name or AMFI "
                    "code (e.g. 'MF:122639'), or specify Direct/Regular")
            if resolved and resolved.get("amfi_code"):
                return rf.symbol_for_code(resolved["amfi_code"])
    except ValueError:
        raise
    except Exception:
        pass
    try:
        from data_pipeline.resolve import resolve_symbol
        return resolve_symbol(raw)
    except Exception:
        return raw.upper().strip()


def upsert_holding(user_id: str, symbol: str, quantity: float | None = None,
                   avg_buy_price: float | None = None, thesis: str | None = None,
                   risk_tolerance: str | None = None, horizon: str | None = None) -> None:
    """Add or update one holding (unique on user_id+symbol).

    `thesis` (Phase-1) is the reason for holding; when provided it stamps thesis_date so a
    later "should I still hold X?" can diff the original rationale against today's data.

    `risk_tolerance` / `horizon` (M22) are THIS holding's own answer, overriding the account
    defaults in `user_context`. Same WYSIWYG semantics as `thesis`: None leaves whatever is stored
    untouched (so a bare qty/price edit can't wipe them), "" clears it back to the default, and a
    value from the vocabulary sets it. The form always sends both, so what you see is what is saved.
    """
    symbol = canonical_symbol(symbol)
    if not symbol:
        raise ValueError("symbol is required")
    admin = get_supabase_admin()
    row = {"user_id": user_id, "symbol": symbol,
           "quantity": quantity, "avg_buy_price": avg_buy_price}
    prefs = {"risk_tolerance": risk_tolerance, "horizon": horizon}
    prefs = {k: clean_pref(k, v) for k, v in prefs.items() if v is not None}
    row.update(prefs)
    # thesis semantics (WYSIWYG from the form): None => leave whatever's stored untouched (a
    # bare add/edit of qty or price), "" => clear it, real text => set it. thesis_date is only
    # (re)stamped when the TEXT actually changes, so editing qty/price keeps the original
    # "recorded {month}" the thesis-check in the system prompt diffs against.
    if thesis is not None:
        thesis = thesis.strip()
        row["thesis"] = thesis or None
        if thesis:
            prev = (admin.table("portfolio").select("thesis,thesis_date")
                    .eq("user_id", user_id).eq("symbol", symbol).limit(1).execute().data or [])
            unchanged = prev and (prev[0].get("thesis") or "").strip() == thesis
            row["thesis_date"] = (prev[0]["thesis_date"] if unchanged
                                  else dt.datetime.now(dt.timezone.utc).isoformat())
        else:
            row["thesis_date"] = None
    try:
        admin.table("portfolio").upsert(row, on_conflict="user_id,symbol").execute()
    except Exception:
        if not prefs:
            raise
        # Un-migrated DB (no per-holding pref columns): save the holding itself rather than lose
        # the whole add over two optional fields. Same degradation as list_holdings above.
        for key in prefs:
            row.pop(key, None)
        admin.table("portfolio").upsert(row, on_conflict="user_id,symbol").execute()


def remove_holding(user_id: str, symbol: str) -> None:
    """Delete one holding by symbol.

    Deletes the raw form too: rows written before symbols were canonicalised can still be sitting
    there under whatever the user typed ("TATA STEEL"), and the delete must reach those.
    """
    admin = get_supabase_admin()
    for sym in {(symbol or "").upper().strip(), canonical_symbol(symbol)} - {""}:
        (admin.table("portfolio")
         .delete().eq("user_id", user_id).eq("symbol", sym).execute())


# --------------------------------------------------------------------------- preferences
def get_context(user_id: str) -> dict[str, Any] | None:
    """This user's DEFAULT preferences row (risk/horizon/goal/notes), or None if unset.

    Since M22 the risk/horizon here are defaults for holdings that don't state their own, plus the
    frame for book-level questions ("suggest a fund") where no single holding applies.
    """
    rows = (get_supabase_admin().table("user_context")
            .select("risk_tolerance,horizon,goal,notes")
            .eq("user_id", user_id).limit(1).execute().data or [])
    return rows[0] if rows else None


def set_context(user_id: str, **fields: Any) -> None:
    """Upsert the user's default preferences. Only whitelisted fields are written.

    risk/horizon go through the same `clean_pref` vocabulary as a holding's own — a default the
    model reads differently from an override would defeat the point of having a default.
    """
    row: dict[str, Any] = {"user_id": user_id,
                           "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    for key in _CONTEXT_FIELDS:
        if key in fields:
            val = fields[key]
            if key in _HOLDING_PREFS:
                row[key] = clean_pref(key, val)
                continue
            row[key] = (val.strip() or None) if isinstance(val, str) else val
    get_supabase_admin().table("user_context").upsert(
        row, on_conflict="user_id").execute()


# --------------------------------------------------------------------------- prompt memory
def build_memory_block(user_id: str) -> str | None:
    """Format the user's holdings + preferences into a compact prompt block.

    Returned text is appended to the system prompt so the model already knows the user's
    cost basis / risk / horizon. Best-effort: any failure returns None so a DB hiccup never
    breaks a chat. Returns None when the user has stored nothing.
    """
    if not user_id:
        return None
    try:
        holdings = list_holdings(user_id)
        context = get_context(user_id) or {}
    except Exception:
        return None

    if not holdings and not any(context.get(k) for k in _CONTEXT_FIELDS):
        return None

    lines: list[str] = ["## User portfolio & preferences (known context — use it, don't re-ask)"]

    if holdings:
        # One line per holding, because each now carries its OWN horizon/risk. Squeezing them onto
        # a single semicolon-joined line is what let the model read one holding's horizon as the
        # whole book's; a per-line "horizon: …" is unambiguous about which stock it belongs to.
        lines.append("- Holdings (each line is ONE position; a horizon/risk stated on it is that "
                     "position's own and overrides the defaults below):")
        for h in holdings:
            sym = h.get("symbol")
            qty, avg = h.get("quantity"), h.get("avg_buy_price")
            if qty and avg:
                entry = f"{sym} ({qty:g} @ ₹{avg:g})"
            elif avg:
                entry = f"{sym} (avg ₹{avg:g})"
            elif qty:
                entry = f"{sym} ({qty:g} shares)"
            else:
                entry = str(sym)
            own = [f"{label} {h[key]}" for key, label in
                   (("horizon", "horizon"), ("risk_tolerance", "risk tolerance"))
                   if h.get(key)]
            entry += f" — {', '.join(own)} (this position)" if own else " — no own horizon/risk set"
            thesis = (h.get("thesis") or "").strip()
            if thesis:
                when = _thesis_month(h.get("thesis_date"))
                entry += f" — thesis{when}: {thesis}"
            lines.append(f"  - {entry}")

    prefs = []
    if context.get("risk_tolerance"):
        prefs.append(f"risk tolerance {context['risk_tolerance']}")
    if context.get("horizon"):
        prefs.append(f"horizon {context['horizon']}")
    if prefs:
        # Explicitly a DEFAULT, not the book's setting: a holding that states its own wins, and a
        # question about a stock they don't hold has nothing else to go on.
        lines.append("- Default preferences (apply ONLY where a holding states none of its own, "
                     "and to a stock they don't hold): " + ", ".join(prefs) + ".")
    if context.get("goal"):
        lines.append(f"- Goal: {context['goal']}")
    if context.get("notes"):
        lines.append(f"- Notes: {context['notes']}")

    return "\n".join(lines)

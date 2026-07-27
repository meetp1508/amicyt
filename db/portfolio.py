"""Per-user portfolio + preferences — the Phase-0 "Memory" pattern.

Backs the Portfolio panel in the Tailwind frontend and, more importantly, feeds
`build_memory_block()` into the system prompt so every answer is personalised (cost basis,
risk, horizon) with ZERO extra LLM calls. Personal data, so — exactly like db/chats.py —
everything goes through the service-role client (get_supabase_admin); RLS blocks the
publishable key from these tables. Every read/write is scoped by user_id (the login email).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from db.client import get_supabase_admin

# Which user_context fields callers may set (whitelist guards against arbitrary columns).
_CONTEXT_FIELDS = ("risk_tolerance", "horizon", "goal", "notes")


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
    """This user's holdings, most-recently-added first."""
    return (get_supabase_admin().table("portfolio")
            .select("symbol,quantity,avg_buy_price,thesis,thesis_date,added_at")
            .eq("user_id", user_id)
            .order("added_at", desc=True).execute().data or [])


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
                   avg_buy_price: float | None = None, thesis: str | None = None) -> None:
    """Add or update one holding (unique on user_id+symbol).

    `thesis` (Phase-1) is the reason for holding; when provided it stamps thesis_date so a
    later "should I still hold X?" can diff the original rationale against today's data.
    """
    symbol = canonical_symbol(symbol)
    if not symbol:
        raise ValueError("symbol is required")
    admin = get_supabase_admin()
    row = {"user_id": user_id, "symbol": symbol,
           "quantity": quantity, "avg_buy_price": avg_buy_price}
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
    """This user's preferences row (risk/horizon/goal/notes), or None if unset."""
    rows = (get_supabase_admin().table("user_context")
            .select("risk_tolerance,horizon,goal,notes")
            .eq("user_id", user_id).limit(1).execute().data or [])
    return rows[0] if rows else None


def set_context(user_id: str, **fields: Any) -> None:
    """Upsert the user's preferences. Only whitelisted fields are written."""
    row: dict[str, Any] = {"user_id": user_id,
                           "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    for key in _CONTEXT_FIELDS:
        if key in fields:
            val = fields[key]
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
        parts = []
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
            thesis = (h.get("thesis") or "").strip()
            if thesis:
                when = _thesis_month(h.get("thesis_date"))
                entry += f" — thesis{when}: {thesis}"
            parts.append(entry)
        lines.append("- Holdings: " + "; ".join(parts))

    prefs = []
    if context.get("risk_tolerance"):
        prefs.append(f"risk tolerance {context['risk_tolerance']}")
    if context.get("horizon"):
        prefs.append(f"horizon {context['horizon']}")
    if context.get("goal"):
        prefs.append(f"goal {context['goal']}")
    if prefs:
        lines.append("- Preferences: " + ", ".join(prefs) + ".")
    if context.get("notes"):
        lines.append(f"- Notes: {context['notes']}")

    return "\n".join(lines)

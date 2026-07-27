"""User-defined alert rules — master-plan-v6 §3. The CONDITIONS half of alerting.

`db/alerts.py` holds the notification FEED (rows the monitor generates). This holds the RULES the
user authors ("tell me if RELIANCE crosses ₹3000"). The monitor reads active rules from here and,
when one trips, writes a row into `alerts` — so the two stay cleanly separated: one produced by the
system, one authored by the user.

PERSONAL DATA, so — like db/portfolio.py and db/alerts.py — every call goes through the service-role
client (get_supabase_admin); RLS blocks the publishable key. Every read/write is scoped by user_id
(the login email). Rules are created ONLY here, from the authenticated /alert-rules endpoints —
never by the model.

Defensive throughout: a database that predates the migration (no `alert_rules` table) makes every
function degrade to "no rules" rather than raising, so the rest of the app is unaffected until the
migration is applied.
"""

from __future__ import annotations

from typing import Any

from db.client import get_supabase_admin, select_all

# The rule types the system understands. A rule_type outside this set is refused at creation, so an
# unknown one can never sit dormant in the table waiting to be silently ignored by the monitor.
#   price_cross            {"direction": "above"|"below", "level": <num>}      symbol required
#   rsi_threshold          {"direction": "above"|"below", "level": <0-100>}    symbol required
#   volume_anomaly         {"ratio": <num >= 1>}   (latest vs 20-day average)  symbol required
#   value_screen_change    {}   (fires when the Graham pass count changes)     symbol required
#   portfolio_concentration{"metric": "hhi"|"top_holding_pct", "level": <num>} symbol MUST be null
RULE_TYPES = frozenset({
    "price_cross", "rsi_threshold", "volume_anomaly",
    "value_screen_change", "portfolio_concentration",
})

# Which rule types are about ONE stock vs the whole book. A symbol on a portfolio rule, or a missing
# symbol on a per-stock rule, is a malformed rule — caught at creation, not discovered at evaluation.
PORTFOLIO_RULES = frozenset({"portfolio_concentration"})


class InvalidRule(ValueError):
    """A rule the API must reject with 400 — malformed condition, unknown type, wrong scope."""


def _validate(rule_type: str, symbol: str | None, condition: dict[str, Any]) -> None:
    """Reject a malformed rule at the door. Every branch here is a way a rule could sit in the
    table looking valid and then either never fire or crash the monitor."""
    if rule_type not in RULE_TYPES:
        raise InvalidRule(f"unknown rule_type '{rule_type}'")
    if not isinstance(condition, dict):
        raise InvalidRule("condition must be an object")

    is_portfolio = rule_type in PORTFOLIO_RULES
    if is_portfolio and symbol:
        raise InvalidRule(f"{rule_type} is a whole-portfolio rule and takes no symbol")
    if not is_portfolio and not symbol:
        raise InvalidRule(f"{rule_type} needs a symbol")

    def _num(key: str) -> float:
        try:
            return float(condition[key])
        except (KeyError, TypeError, ValueError):
            raise InvalidRule(f"{rule_type} needs a numeric '{key}'")

    if rule_type in ("price_cross", "rsi_threshold"):
        if condition.get("direction") not in ("above", "below"):
            raise InvalidRule(f"{rule_type} needs direction 'above' or 'below'")
        level = _num("level")
        if rule_type == "rsi_threshold" and not (0 <= level <= 100):
            raise InvalidRule("rsi_threshold level must be between 0 and 100")
    elif rule_type == "volume_anomaly":
        if _num("ratio") < 1:
            raise InvalidRule("volume_anomaly ratio must be at least 1 (× the 20-day average)")
    elif rule_type == "portfolio_concentration":
        if condition.get("metric") not in ("hhi", "top_holding_pct"):
            raise InvalidRule("portfolio_concentration metric must be 'hhi' or 'top_holding_pct'")
        _num("level")
    # value_screen_change takes an empty condition — nothing to validate beyond the symbol above.


def create_rule(user_id: str, rule_type: str, condition: dict[str, Any],
                symbol: str | None = None) -> dict[str, Any]:
    """Insert one active rule after validating it. Returns the stored row. Raises InvalidRule.

    The symbol is canonicalised (and, by the caller, ingested) so it matches the ticker the nightly
    scan and every tool key on — the same reason db/portfolio.canonical_symbol exists.
    """
    if not user_id:
        raise InvalidRule("sign-in required")
    sym: str | None = None
    if symbol:
        from db.portfolio import canonical_symbol
        try:
            sym = canonical_symbol(symbol) or None
        except ValueError as e:
            # canonical_symbol raises a PLAIN ValueError when a name resolves to several fund
            # schemes. InvalidRule subclasses ValueError, not the reverse, so the endpoint's
            # `except InvalidRule` did not catch it and a bad symbol came back as a 500 instead of
            # the 400 with the reason. Re-raise as the type the API contract is written in. (H7.)
            raise InvalidRule(str(e)) from e
    _validate(rule_type, sym, condition)

    row = {"user_id": user_id, "symbol": sym, "rule_type": rule_type,
           "condition": condition, "status": "active"}
    inserted = get_supabase_admin().table("alert_rules").insert(row).execute().data
    return inserted[0] if inserted else row


def list_rules(user_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """This user's rules, newest first. [] on an un-migrated DB rather than a crash."""
    try:
        return (get_supabase_admin().table("alert_rules")
                .select("id,symbol,rule_type,condition,status,created_at,triggered_at")
                .eq("user_id", user_id)
                .order("created_at", desc=True).limit(limit).execute().data or [])
    except Exception:
        return []


def active_rules(user_id: str | None = None) -> list[dict[str, Any]]:
    """Active rules to evaluate — all users (the monitor) or one. [] on an un-migrated DB.

    Reads `state` too: value_screen_change diffs against it.

    Paged with select_all, because the no-user_id call IS a whole-table read — it builds the
    monitor's work list. A bare .execute() is capped at 1000 rows SILENTLY, so past that many
    active rules the users beyond the cut-off simply stopped being monitored: no error, no log
    line, and no missing alert anyone could notice. Same cap that produced BUGS M4. (BUGS H9.)
    """
    try:
        q = (get_supabase_admin().table("alert_rules")
             .select("id,user_id,symbol,rule_type,condition,state,status")
             .eq("status", "active"))
        if user_id:
            q = q.eq("user_id", user_id)
        return select_all(q)
    except Exception:
        return []


def active_rule_user_ids() -> list[str]:
    """Distinct user_ids with at least one active rule (the monitor's second work list)."""
    return list(dict.fromkeys(r["user_id"] for r in active_rules() if r.get("user_id")))


def mark_triggered(rule_id: int, state: dict[str, Any] | None = None) -> None:
    """Flip a fired rule to 'triggered' so it stops re-alerting until the user re-arms it.

    Standard alert UX: a price that sits above its level should notify ONCE, not every night. The
    user re-activates or deletes it from the UI. Best-effort — a persistence hiccup must not sink
    the monitor run.
    """
    import datetime as dt

    patch: dict[str, Any] = {"status": "triggered",
                             "triggered_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                             "last_checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    if state is not None:
        patch["state"] = state
    try:
        get_supabase_admin().table("alert_rules").update(patch).eq("id", rule_id).execute()
    except Exception:
        pass


def touch(rule_id: int, state: dict[str, Any] | None = None) -> None:
    """Record that a still-un-triggered rule was evaluated (and update its change-detection state)."""
    import datetime as dt

    patch: dict[str, Any] = {"last_checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    if state is not None:
        patch["state"] = state
    try:
        get_supabase_admin().table("alert_rules").update(patch).eq("id", rule_id).execute()
    except Exception:
        pass


def reactivate(user_id: str, rule_id: int) -> None:
    """Re-arm a triggered rule (user action). Scoped by user_id so one user can't touch another's."""
    try:
        (get_supabase_admin().table("alert_rules")
         .update({"status": "active", "triggered_at": None})
         .eq("user_id", user_id).eq("id", rule_id).execute())
    except Exception:
        pass


def delete_rule(user_id: str, rule_id: int) -> None:
    """Delete one rule, scoped by user_id (an IDOR guard: the id alone is not enough)."""
    try:
        (get_supabase_admin().table("alert_rules")
         .delete().eq("user_id", user_id).eq("id", rule_id).execute())
    except Exception:
        pass

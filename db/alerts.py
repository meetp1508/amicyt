"""Proactive alerts — persistence for the Phase-2 autonomous monitor.

Alerts are generated OFF the chat path by data_pipeline/monitor.py (daily cron) and read back
by the frontend bell. Personal data, so — like db/portfolio.py — everything goes through the
service-role client (get_supabase_admin); RLS blocks the publishable key. Scoped by user_id.
"""

from __future__ import annotations

from typing import Any

from db.client import get_supabase_admin, select_all


def all_portfolio_user_ids() -> list[str]:
    """Distinct user_ids that have at least one holding (the monitor's work list)."""
    rows = select_all(get_supabase_admin().table("portfolio").select("user_id"))
    return list(dict.fromkeys(r["user_id"] for r in rows if r.get("user_id")))


def create_alert(user_id: str, symbol: str, kind: str, message: str,
                 as_of_date: str | None = None) -> None:
    """Insert one alert, ignoring duplicates for the same (symbol, kind, day). Best-effort."""
    try:
        (get_supabase_admin().table("alerts").upsert(
            {"user_id": user_id, "symbol": symbol, "kind": kind,
             "message": message, "as_of_date": as_of_date},
            on_conflict="user_id,symbol,kind,as_of_date",
            ignore_duplicates=True).execute())
    except Exception:
        pass


def list_alerts(user_id: str, unseen_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    """This user's alerts, newest first."""
    q = (get_supabase_admin().table("alerts")
         .select("id,symbol,kind,message,as_of_date,created_at,seen")
         .eq("user_id", user_id))
    if unseen_only:
        q = q.eq("seen", False)
    return q.order("created_at", desc=True).limit(limit).execute().data or []


def unseen_count(user_id: str) -> int:
    """How many unread alerts this user has (for the bell badge)."""
    res = (get_supabase_admin().table("alerts")
           .select("id", count="exact")
           .eq("user_id", user_id).eq("seen", False).execute())
    return res.count or 0


def mark_seen(user_id: str) -> None:
    """Mark all of this user's alerts as read. Best-effort."""
    try:
        (get_supabase_admin().table("alerts").update({"seen": True})
         .eq("user_id", user_id).eq("seen", False).execute())
    except Exception:
        pass

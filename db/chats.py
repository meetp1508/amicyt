"""Saved chats — conversation & message persistence for logged-in users.

Backs the ChatGPT-style sidebar in frontend/app.py. Personal data, so everything goes through
the service-role client (get_supabase_admin) — RLS blocks the publishable key from these tables.
Every read is scoped by user_id (the Google account email) at the app layer.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from db.client import get_supabase_admin

TITLE_MAX = 40   # display budget for a sidebar row; orchestrator/titles.py composes within it


def list_conversations(user_id: str) -> list[dict[str, Any]]:
    """This user's conversations, newest-updated first."""
    return (get_supabase_admin().table("conversations")
            .select("id,title,updated_at")
            .eq("user_id", user_id)
            .order("updated_at", desc=True).execute().data or [])


def owns_conversation(user_id: str, conversation_id: str) -> bool:
    """True if this conversation exists and belongs to user_id (guards writes/reads)."""
    if not user_id or not conversation_id:
        return False
    rows = (get_supabase_admin().table("conversations")
            .select("id").eq("id", conversation_id).eq("user_id", user_id)
            .limit(1).execute().data or [])
    return bool(rows)


def create_conversation(user_id: str, title: str = "New chat") -> str:
    """Create a conversation for the user; returns its id."""
    res = (get_supabase_admin().table("conversations")
           .insert({"user_id": user_id, "title": title}).execute())
    return res.data[0]["id"]


def get_messages(conversation_id: str) -> list[dict[str, Any]]:
    """All messages in a conversation, chronological."""
    return (get_supabase_admin().table("messages")
            .select("id,role,content,tools_called,interaction_id,created_at")
            .eq("conversation_id", conversation_id)
            .order("created_at").execute().data or [])


def add_message(conversation_id: str, role: str, content: str,
                tools_called: list | None = None,
                interaction_id: int | None = None) -> int:
    """Append a message and bump the conversation's updated_at. Returns the message id."""
    admin = get_supabase_admin()
    res = admin.table("messages").insert({
        "conversation_id": conversation_id, "role": role, "content": content,
        "tools_called": tools_called or [], "interaction_id": interaction_id,
    }).execute()
    admin.table("conversations").update(
        {"updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    ).eq("id", conversation_id).execute()
    return res.data[0]["id"]


def rename_conversation(conversation_id: str, title: str) -> None:
    get_supabase_admin().table("conversations").update(
        {"title": title[:TITLE_MAX] or "New chat"}).eq("id", conversation_id).execute()


def delete_conversation(conversation_id: str) -> None:
    """Delete a conversation; its messages go too (ON DELETE CASCADE)."""
    get_supabase_admin().table("conversations").delete().eq("id", conversation_id).execute()

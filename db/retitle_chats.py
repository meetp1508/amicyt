"""One-off backfill: re-title conversations saved before orchestrator/titles.py existed.

Those rows were titled by truncating the first user message to 40 chars, so a sidebar of real
chats reads "What should i do to …" four times over. Everything needed to title them properly is
already stored — the first user message, the answer it got, and the tools that answer ran — so
this recomputes each title with titles.make_title() and writes it back.

    python -m db.retitle_chats                  # dry run: print what WOULD change
    python -m db.retitle_chats --apply          # write the new titles
    python -m db.retitle_chats --apply --user someone@example.com

Only the title column is touched, and only for chats whose title still differs. Nothing is lost:
a title is derived from messages that stay exactly where they are.
"""

from __future__ import annotations

import argparse

from db.chats import get_messages, rename_conversation
from db.client import get_supabase_admin, select_all
from orchestrator.titles import make_title


def _conversations(user: str | None) -> list[dict]:
    q = get_supabase_admin().table("conversations").select("id,user_id,title")
    if user:
        q = q.eq("user_id", user)
    return select_all(q)          # select_all: PostgREST silently caps a bare .execute() at 1000


def _first_exchange(conversation_id: str) -> tuple[str, str | None, list]:
    """(first user message, the answer it got, the tools that answer ran)."""
    msgs = get_messages(conversation_id)
    question = next((m["content"] for m in msgs if m["role"] == "user"), "")
    answer = next((m for m in msgs if m["role"] == "assistant"), None)
    return question, (answer or {}).get("content"), (answer or {}).get("tools_called") or []


def retitle(user: str | None = None, apply: bool = False) -> list[tuple[str, str]]:
    """Recompute every conversation's title. Returns the (old, new) pairs that differ."""
    changed: list[tuple[str, str]] = []
    for conv in _conversations(user):
        question, answer, tools = _first_exchange(conv["id"])
        if not question:
            continue                       # an empty chat has nothing to be titled from
        new = make_title(question, tools, answer)
        old = conv.get("title") or ""
        if new == old:
            continue
        changed.append((old, new))
        if apply:
            rename_conversation(conv["id"], new)
    return changed


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="write the titles (default: dry run)")
    ap.add_argument("--user", help="limit to one user's chats (their email)")
    args = ap.parse_args()

    rows = retitle(args.user, args.apply)
    for old, new in rows:
        print(f"  {old!r:<46} → {new!r}")
    verb = "Renamed" if args.apply else "Would rename"
    print(f"\n{verb} {len(rows)} conversation(s)."
          + ("" if args.apply else "  Re-run with --apply to write them."))

"""One-off migration for the QA security fixes (BUGS.md C2 + M6).

Idempotent — safe to re-run. The same statements live in db/schema.sql, so a fresh database gets
them from there; this exists for the database that is already deployed.

    PYTHONPATH=. python db/migrate_qa_fixes.py

C2 (account takeover): `users` gains a `provider` column and `password_hash` becomes nullable, so
     Google sign-ins can be recorded as rows. The row is what claims the email address —
     without it, anyone could sign up with a Google user's address and inherit their chats.

M6 (data exposure): RLS goes ON for `interaction_log`. It holds user_input/final_response, i.e.
     the same personal content as `messages`, but was readable by the publishable/anon key.
     db/client.py now reaches it through the service-role client, so this is safe to enable.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db.client import get_pg_connection  # noqa: E402

STATEMENTS = [
    ("users.provider",
     "alter table users add column if not exists provider text default 'password'"),
    ("users.password_hash nullable",
     "alter table users alter column password_hash drop not null"),
    ("backfill existing rows to provider='password'",
     "update users set provider = 'password' where provider is null"),
    ("interaction_log RLS",
     "alter table interaction_log enable row level security"),
]


def main() -> None:
    with get_pg_connection() as conn, conn.cursor() as cur:
        for label, sql in STATEMENTS:
            cur.execute(sql)
            print(f"  ok  {label}")
        conn.commit()

        cur.execute("select email, provider, (password_hash is not null) as has_pw from users")
        print("\nusers:")
        for email, provider, has_pw in cur.fetchall():
            masked = email[:3] + "***@" + email.split("@")[-1]
            print(f"  {masked:24} provider={provider:9} password={'yes' if has_pw else 'no'}")

        cur.execute("select relrowsecurity from pg_class where relname = 'interaction_log'")
        print(f"\ninteraction_log RLS enabled: {cur.fetchone()[0]}")


if __name__ == "__main__":
    main()

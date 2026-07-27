"""One-off migration for master-plan-v6 §3 (user-defined alert rules).

Idempotent — safe to re-run. The same statements live in db/schema.sql, so a fresh database gets
them from there; this exists for the database that is already deployed.

    PYTHONPATH=. python db/migrate_alert_rules.py

Adds:
  * `alert_rules` — the user-authored conditions the monitor evaluates (distinct from `alerts`, the
    generated notification feed). RLS on, so only the service-role key reaches it.
  * `market_scan.volume_ratio` — latest volume vs its 20-day average, so a 'volume_anomaly' rule
    reads a precomputed number instead of recomputing anything in the cron.

Both are wrapped defensively at the read sites too (db/alert_rules.py, data_pipeline/monitor.py), so
a database that predates this migration keeps working with the alerts FEATURE simply switched off —
this migration is what switches it on.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db.client import get_pg_connection  # noqa: E402

STATEMENTS = [
    ("alert_rules table", """
        create table if not exists alert_rules (
          id bigserial primary key,
          user_id text not null,
          symbol text,
          rule_type text not null,
          condition jsonb not null,
          state jsonb,
          status text default 'active',
          created_at timestamptz default now(),
          triggered_at timestamptz,
          last_checked_at timestamptz
        )"""),
    ("alert_rules user index",
     "create index if not exists alert_rules_user_idx on alert_rules(user_id, status)"),
    ("alert_rules RLS",
     "alter table alert_rules enable row level security"),
    ("market_scan.volume_ratio",
     "alter table market_scan add column if not exists volume_ratio numeric"),
]


def main() -> None:
    with get_pg_connection() as conn, conn.cursor() as cur:
        for label, sql in STATEMENTS:
            cur.execute(sql)
            print(f"  ok  {label}")
        conn.commit()

        cur.execute("select relrowsecurity from pg_class where relname = 'alert_rules'")
        print(f"\nalert_rules RLS enabled: {cur.fetchone()[0]}")


if __name__ == "__main__":
    main()

"""One-off migration for PER-HOLDING risk tolerance + horizon (BUGS.md M22).

Idempotent — safe to re-run. The same statements live in db/schema.sql, so a fresh database gets
them from there; this exists for the database that is already deployed.

    PYTHONPATH=. python db/migrate_holding_prefs.py

M22: `portfolio` gains `risk_tolerance` and `horizon`, both nullable. NULL means "use my
     user_context default", so every existing holding keeps behaving exactly as it does today and
     nothing needs backfilling. Until this runs, db/portfolio.py degrades: the Portfolio panel and
     the prompt memory block simply carry no per-holding preference.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db.client import get_pg_connection  # noqa: E402

STATEMENTS = [
    ("portfolio.risk_tolerance",
     "alter table portfolio add column if not exists risk_tolerance text"),
    ("portfolio.horizon",
     "alter table portfolio add column if not exists horizon text"),
]


def main() -> None:
    with get_pg_connection() as conn, conn.cursor() as cur:
        for label, sql in STATEMENTS:
            cur.execute(sql)
            print(f"  ok  {label}")
        conn.commit()

        cur.execute("""select column_name, is_nullable from information_schema.columns
                       where table_name = 'portfolio'
                         and column_name in ('risk_tolerance', 'horizon')
                       order by column_name""")
        print("\nportfolio columns:")
        for name, nullable in cur.fetchall():
            print(f"  {name:16} nullable={nullable}")

        cur.execute("""select count(*) filter (where horizon is not null),
                              count(*) filter (where risk_tolerance is not null),
                              count(*) from portfolio""")
        with_h, with_r, total = cur.fetchone()
        print(f"\nholdings: {total} total — {with_h} with an own horizon, {with_r} with an own risk "
              "(the rest fall back to the user_context default)")


if __name__ == "__main__":
    main()

"""One-off migration for master-plan-v6 §4 (mutual funds).

Idempotent — safe to re-run. The same statement lives in db/schema.sql, so a fresh database gets it
from there; this exists for the database that is already deployed.

    PYTHONPATH=. python db/migrate_funds.py

Adds `fund_details` — the fund-specific metadata + CAGRs (the NAV series itself reuses
price_history, and 'mutual_fund' is just a new instrument_type, which needs no DDL). The reads in
data_pipeline/ingest_funds.py and orchestrator/tools.get_fund_overview are wrapped defensively, so a
database that predates this migration keeps working with the funds FEATURE simply switched off —
this migration switches it on.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db.client import get_pg_connection  # noqa: E402

STATEMENTS = [
    ("fund_details table", """
        create table if not exists fund_details (
          id bigserial primary key,
          instrument_id int references instruments(id),
          amfi_code text unique,
          scheme_name text,
          fund_house text,
          category text,
          scheme_type text,
          plan text,
          option text,
          isin text,
          expense_ratio numeric,
          cagr_1y numeric, cagr_3y numeric, cagr_5y numeric,
          nav_as_of date,
          fetched_at timestamptz default now(),
          unique(instrument_id)
        )"""),
]


def main() -> None:
    with get_pg_connection() as conn, conn.cursor() as cur:
        for label, sql in STATEMENTS:
            cur.execute(sql)
            print(f"  ok  {label}")
        conn.commit()
        cur.execute("select count(*) from fund_details")
        print(f"\nfund_details rows: {cur.fetchone()[0]}")


if __name__ == "__main__":
    main()

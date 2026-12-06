"""Additive migration: SEC Form N-PORT index tables (#13). DRY RUN by default.

Creates the four ``sec_nport_*`` tables (``IF NOT EXISTS``) whose DDL lives in
``openbb_sec.utils.nport_index`` (the single source of truth); it never alters
or drops anything. ``ingest_sec_nport`` writes these tables and the
``fmp_cached`` ETF-holdings ``_try_nport`` tier reads them.

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.migrate_sec_nport --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.migrate_sec_nport --database <db> --apply

The SPDR rows of ``sec_nport_fund_map`` are seeded (idempotently) by the first
non-dry-run ``ingest_sec_nport`` run, not by this migration. The script prints
the database name and which tables exist; never the host, user or password.
"""

# CLI: prints are its output (DDL and table names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import sys
from typing import Any

from openbb_sec.utils import nport_index

from portfolio_utils.import_wizard.migrate_bank_transactions import _connect

TABLES = (
    "sec_nport_filings",
    "sec_nport_holdings",
    "sec_nport_fund_map",
    "sec_nport_ingest_runs",
)
DDL = nport_index.ALL_DDL


def table_exists(cursor: Any, table: str) -> bool:
    """Whether ``table`` (one of :data:`TABLES`) exists in the current database."""
    if table not in TABLES:
        raise ValueError("unknown table")
    cursor.execute("SHOW TABLES LIKE %s", (table,))
    return cursor.fetchone() is not None


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the SEC N-PORT index tables (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    for ddl in DDL:
        print(ddl.strip() + ";")
    if not args.apply:
        print("dry run: nothing executed (add --apply to create the tables)")
        return 0
    if not args.yes:
        typed = input(f"type the database name to apply to {args.database}: ")
        if typed.strip() != args.database:
            print("aborted: database name did not match")
            return 2
    conn = connect(args.database)
    try:
        cur = conn.cursor()
        for table, ddl in zip(TABLES, DDL):
            if table_exists(cur, table):
                print(f"{table} already exists: nothing to do")
                continue
            cur.execute(ddl)
            conn.commit()
            print(f"{table} created" if table_exists(cur, table) else "create failed")
        missing = [t for t in TABLES if not table_exists(cur, t)]
        return 1 if missing else 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())

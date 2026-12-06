"""Additive migration: advisor report exports and their download log (#1516 b).

DRY RUN by default. Creates ``advisor_report_export`` and
``advisor_report_download`` (``CREATE TABLE IF NOT EXISTS`` only); it never
alters or drops anything. An export row records one owner approval (role and
time, one-time) of one report run and the SHA-256 of the file written under
``<evidence store>/exports``; a download row records the export id and that
hash, never a value, name or account number (see ``report_exports``).

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.import_wizard.migrate_report_exports --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.migrate_report_exports --database <db> --apply

Run ``migrate_report_runs`` first: an export refers to a report run. The
script prints the database name and which tables exist; never the host, user
or password.
"""

# CLI: prints are its output (DDL and table names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import sys
from typing import Any

from .migrate_bank_transactions import _connect

EXPORT_TABLE = "advisor_report_export"
DOWNLOAD_TABLE = "advisor_report_download"
TABLES = (EXPORT_TABLE, DOWNLOAD_TABLE)

EXPORT_DDL = f"""
CREATE TABLE IF NOT EXISTS {EXPORT_TABLE} (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    export_id          VARCHAR(40)  NOT NULL,              -- EXP-<16 hex>
    report_id          VARCHAR(80)  NOT NULL,              -- advisor_report_run.report_id
    export_format      VARCHAR(10)  NOT NULL,              -- csv | md
    state              VARCHAR(20)  NOT NULL,              -- pending | approved | failed | expired
    requested_at       DATETIME     NOT NULL,              -- UTC
    approved_at        DATETIME     NULL,                  -- UTC; set once
    approved_role      VARCHAR(20)  NOT NULL DEFAULT '',   -- owner | advisor
    file_sha256        VARCHAR(64)  NOT NULL DEFAULT '',   -- file name = <sha256>.<format>
    expires_at         DATETIME     NULL,                  -- approved_at + 30 days
    UNIQUE KEY uq_advisor_report_export (export_id),
    INDEX idx_advisor_report_export_state (state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

DOWNLOAD_DDL = f"""
CREATE TABLE IF NOT EXISTS {DOWNLOAD_TABLE} (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    export_id          VARCHAR(40)  NOT NULL,
    file_sha256        VARCHAR(64)  NOT NULL,
    downloaded_at      DATETIME     NOT NULL,              -- UTC
    INDEX idx_advisor_report_download_export (export_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

EXPORT_TABLE_DDL = (EXPORT_DDL, DOWNLOAD_DDL)

# The same shape in the SQLite sandbox (created on first use by publish).
EXPORT_SANDBOX_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {EXPORT_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, export_id TEXT NOT NULL UNIQUE,
        report_id TEXT NOT NULL, export_format TEXT NOT NULL,
        state TEXT NOT NULL, requested_at TEXT NOT NULL, approved_at TEXT,
        approved_role TEXT NOT NULL DEFAULT '',
        file_sha256 TEXT NOT NULL DEFAULT '', expires_at TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS {DOWNLOAD_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, export_id TEXT NOT NULL,
        file_sha256 TEXT NOT NULL, downloaded_at TEXT NOT NULL)""",
)


def table_exists(cursor: Any, table: str) -> bool:
    """Whether ``table`` (one of :data:`TABLES`) exists in the current database."""
    if table not in TABLES:
        raise ValueError("unknown table")
    cursor.execute("SHOW TABLES LIKE %s", (table,))
    return cursor.fetchone() is not None


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the advisor report export tables (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    for ddl in EXPORT_TABLE_DDL:
        print(ddl + ";")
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
        for table, ddl in zip(TABLES, EXPORT_TABLE_DDL):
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

"""SQLite-backed stand-in for the fmp_cached MySQL connection pool.

Shared by the paper-engine tests so the MySQL engine runs without a live
MySQL: ``_FakePool`` hands out connections over one SQLite file and
``_rewrite`` maps the MySQL DDL and dialect to SQLite. Not a test module.
"""

# ruff: noqa: D101, D102, D103, D105

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from openbb_techtrade.execution.mysql_paper_engine import (
    _PI_PAPER_ACCOUNT_DDL,
    _PI_PAPER_FILL_DDL,
    _PI_PAPER_LOT_DDL,
    _PI_PAPER_ORDER_DDL,
    _PI_PAPER_ORDER_IDEMPOTENCY_INDEX_DDL,
    _PI_PAPER_POSITION_DDL,
)

_DDL_MAP: dict[str, str] = {
    _PI_PAPER_ACCOUNT_DDL: (
        "CREATE TABLE IF NOT EXISTS pi_paper_account ("
        " run_id TEXT NOT NULL DEFAULT 'live',"
        " strategy_id TEXT NOT NULL DEFAULT 'default',"
        " account_id TEXT NOT NULL DEFAULT 'paper',"
        " starting_cash TEXT NOT NULL,"
        " cash TEXT NOT NULL,"
        " realized_pl TEXT NOT NULL,"
        " created_at TEXT NOT NULL,"
        " PRIMARY KEY (run_id, strategy_id, account_id)"
        ")"
    ),
    _PI_PAPER_ORDER_DDL: (
        "CREATE TABLE IF NOT EXISTS pi_paper_order ("
        " order_id TEXT NOT NULL,"
        " run_id TEXT NOT NULL DEFAULT 'live',"
        " strategy_id TEXT NOT NULL DEFAULT 'default',"
        " account_id TEXT NOT NULL DEFAULT 'paper',"
        " symbol TEXT NOT NULL,"
        " side TEXT NOT NULL,"
        " quantity TEXT NOT NULL,"
        " order_type TEXT NOT NULL,"
        " limit_price TEXT,"
        " status TEXT NOT NULL,"
        " submitted_at TEXT NOT NULL,"
        " plan_id TEXT NOT NULL DEFAULT '',"
        " batch_sha256 TEXT NOT NULL DEFAULT '',"
        " PRIMARY KEY (run_id, strategy_id, account_id, order_id)"
        ")"
    ),
    _PI_PAPER_FILL_DDL: (
        "CREATE TABLE IF NOT EXISTS pi_paper_fill ("
        " fill_id TEXT NOT NULL,"
        " run_id TEXT NOT NULL DEFAULT 'live',"
        " strategy_id TEXT NOT NULL DEFAULT 'default',"
        " account_id TEXT NOT NULL DEFAULT 'paper',"
        " order_id TEXT NOT NULL,"
        " symbol TEXT NOT NULL,"
        " side TEXT NOT NULL,"
        " filled_qty TEXT NOT NULL,"
        " price TEXT NOT NULL,"
        " commission TEXT NOT NULL,"
        " filled_at TEXT NOT NULL,"
        " fill_mode TEXT NOT NULL DEFAULT 'OPERATOR_RECORDED',"
        " PRIMARY KEY (run_id, strategy_id, account_id, fill_id)"
        ")"
    ),
    _PI_PAPER_POSITION_DDL: (
        "CREATE TABLE IF NOT EXISTS pi_paper_position ("
        " run_id TEXT NOT NULL DEFAULT 'live',"
        " strategy_id TEXT NOT NULL DEFAULT 'default',"
        " account_id TEXT NOT NULL DEFAULT 'paper',"
        " symbol TEXT NOT NULL,"
        " quantity TEXT NOT NULL,"
        " avg_cost TEXT NOT NULL,"
        " realized_pl TEXT NOT NULL,"
        " last_updated TEXT NOT NULL,"
        " PRIMARY KEY (run_id, strategy_id, account_id, symbol)"
        ")"
    ),
    _PI_PAPER_LOT_DDL: (
        "CREATE TABLE IF NOT EXISTS _pi_paper_lot ("
        " lot_id TEXT NOT NULL,"
        " run_id TEXT NOT NULL DEFAULT 'live',"
        " strategy_id TEXT NOT NULL DEFAULT 'default',"
        " account_id TEXT NOT NULL DEFAULT 'paper',"
        " symbol TEXT NOT NULL,"
        " qty TEXT NOT NULL,"
        " cost_per_unit TEXT NOT NULL,"
        " opened_at TEXT NOT NULL,"
        " opening_fill_id TEXT NOT NULL,"
        " closed_at TEXT,"
        " closing_fill_id TEXT,"
        " PRIMARY KEY (run_id, strategy_id, account_id, lot_id)"
        ")"
    ),
    _PI_PAPER_ORDER_IDEMPOTENCY_INDEX_DDL: (
        "CREATE INDEX IF NOT EXISTS ix_pi_paper_order_idempotency "
        "ON pi_paper_order "
        "(run_id, strategy_id, account_id, plan_id, batch_sha256, order_id)"
    ),
}


def _rewrite(sql: str) -> str:
    if sql in _DDL_MAP:
        return _DDL_MAP[sql]
    # Strip MySQL-only INDEX clauses in CREATE TABLE (not that we hit them
    # since DDLs are mapped above), then rewrite placeholders.
    out = sql.replace("%s", "?").replace(" FOR UPDATE", "")
    out = out.replace(
        "ON DUPLICATE KEY UPDATE account_id = account_id",
        "ON CONFLICT(run_id, strategy_id, account_id) DO NOTHING",
    )
    out = out.replace(
        "ON DUPLICATE KEY UPDATE order_id = order_id",
        "ON CONFLICT(run_id, strategy_id, account_id, order_id) DO NOTHING",
    )
    # sqlite doesn't grok DATETIME/ENUM in generic SELECT/UPDATE; the DDLs
    # already mapped. Nothing else to rewrite.
    return out


class _CursorShim:
    def __init__(self, real: sqlite3.Cursor, statements: list[str]) -> None:
        self._real = real
        self._statements = statements

    def execute(self, sql: str, params: tuple | None = None) -> Any:
        self._statements.append(sql)
        return self._real.execute(_rewrite(sql), params or ())

    def executemany(self, sql: str, seq: list[tuple]) -> Any:
        return self._real.executemany(_rewrite(sql), seq)

    def fetchone(self) -> Any:
        return self._real.fetchone()

    def fetchall(self) -> Any:
        return self._real.fetchall()

    def close(self) -> None:
        self._real.close()


class _SqliteConn:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: list[str],
        statements: list[str],
        *,
        owns_raw: bool = False,
    ) -> None:
        self._conn = conn
        self._events = events
        self._statements = statements
        self._owns_raw = owns_raw

    def cursor(self) -> Any:
        return _CursorShim(self._conn.cursor(), self._statements)

    def begin(self) -> None:
        self._events.append("begin")
        self._conn.execute("BEGIN")

    def commit(self) -> None:
        self._events.append("commit")
        self._conn.commit()

    def rollback(self) -> None:
        self._events.append("rollback")
        self._conn.rollback()

    def close(self) -> None:
        self._events.append("close")
        if self._owns_raw:
            self._conn.close()


class _FakePool:
    def __init__(self, path: Path | str = ":memory:") -> None:
        self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row
        self.events: list[str] = []
        self.statements: list[str] = []

    @contextmanager
    def get_connection(self) -> Iterator[_SqliteConn]:
        self.events.append("enter")
        try:
            yield _SqliteConn(self._conn, self.events, self.statements)
        finally:
            self.events.append("exit")

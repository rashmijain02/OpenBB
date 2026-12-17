"""SQLite-backed fake DB-API connection for the mirror repository tests (#1554).

Real transaction semantics (one SQLite file, many connections: uncommitted rows
are invisible to other connections and vanish on rollback/close). The schema is
generated from ``migrate_source_mirror.TABLES`` so a column-name drift between
the repository and the DDL fails here. Key guard triggers are emulated.

MySQL-only statements are intercepted: ``SELECT DATABASE()`` returns the
configured name, ``SET SESSION`` is a no-op and the ``information_schema`` size
probe returns ``schema_bytes``, a trailing ``FOR UPDATE`` is dropped (SQLite
has no row locks). ``%s`` placeholders become ``?``.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm


class FakeOperationalError(Exception):
    """Stands in for ``pymysql.err.OperationalError`` (injected failure)."""


_CHILD_TABLES = (
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
    "source_payload_observations",
)


def _sqlite_ddl() -> list[str]:
    out = []
    for table in mm.TABLES:
        cols = mm._column_names(table)  # pylint: disable=protected-access
        defs = []
        for name in cols:
            if name == "id":
                rowid = table.columns[0] == mm.PK_ROWID
                defs.append(
                    "id INTEGER PRIMARY KEY AUTOINCREMENT"
                    if rowid
                    else "id TEXT PRIMARY KEY"
                )
            elif name == "created_at":
                defs.append("created_at TEXT DEFAULT CURRENT_TIMESTAMP")
            elif name in ("window_start", "window_end"):
                defs.append(f"{name} TEXT NOT NULL DEFAULT '{mm.SENTINEL_DATE}'")
            elif name in ("position_discriminator",):
                defs.append(f"{name} TEXT NOT NULL DEFAULT ''")
            else:
                defs.append(name)
        for key in table.keys:
            match = re.match(r"UNIQUE KEY \w+ \((.*)\)", key)
            if match:
                defs.append(f"UNIQUE ({match.group(1)})")
        out.append(f"CREATE TABLE {table.name} ({', '.join(defs)})")
    committed = (
        "EXISTS (SELECT 1 FROM source_snapshot_batches b "
        "WHERE b.id = NEW.batch_id AND b.committed_at IS NOT NULL)"
    )
    for child in _CHILD_TABLES:
        out.append(
            f"CREATE TRIGGER trg_{child}_bi BEFORE INSERT ON {child} "
            f"WHEN {committed} BEGIN "
            "SELECT RAISE(ABORT, 'rows of a committed batch are frozen'); END"
        )
    out.append(
        "CREATE TRIGGER trg_batches_bu BEFORE UPDATE ON source_snapshot_batches "
        "WHEN OLD.committed_at IS NOT NULL BEGIN "
        "SELECT RAISE(ABORT, 'committed batch is frozen'); END"
    )
    out.append(
        "CREATE TRIGGER trg_payloads_bd BEFORE DELETE ON source_payloads BEGIN "
        "SELECT RAISE(ABORT, 'append-only'); END"
    )
    return out


def _param(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else str(value)
    return value


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self.connection = conn  # DB-API extension (pymysql has it too)
        self._cur = conn.raw.cursor()
        self._result: list[tuple] = []
        self.lastrowid: int | None = None
        self.rowcount = -1

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        db = self._conn.db
        params = tuple(params or ())
        db.statements.append((sql, params))
        db.events.append(("execute", sql))
        if db.fail_on and db.fail_on in sql:
            raise db.fail_exc or FakeOperationalError("injected failure")
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT DATABASE()"):
            self._result = [(db.database,)]
            return 1
        if head.startswith("SELECT GET_LOCK("):
            self._result = [(db.lock_result,)]
            return 1
        if head.startswith("SET "):
            self._result = []
            return 0
        if "INFORMATION_SCHEMA" in head:
            self._result = [(db.schema_bytes,)]
            return 1
        if head.endswith(" FOR UPDATE"):
            # SQLite has no row locks; one writer at a time is its default.
            sql = sql.rstrip()[: -len(" FOR UPDATE")]
        if "%s" not in sql and params:
            raise AssertionError("parameters given without placeholders")
        self._cur.execute(sql.replace("%s", "?"), tuple(_param(p) for p in params))
        self.lastrowid = self._cur.lastrowid
        self.rowcount = self._cur.rowcount
        self._result = (
            [tuple(r) for r in self._cur.fetchall()]
            if head.startswith("SELECT")
            else []
        )
        return self.rowcount

    def fetchone(self) -> tuple | None:
        return self._result.pop(0) if self._result else None

    def fetchall(self) -> list[tuple]:
        out, self._result = self._result, []
        return out

    def close(self) -> None:
        self._cur.close()


class _FakeConn:
    def __init__(self, db: FakeMirrorDB) -> None:
        self.db = db
        self.raw = sqlite3.connect(db.path, timeout=1)
        self.closed = False

    def begin(self) -> None:
        self.db.events.append(("begin", ""))

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.db.commits += 1
        self.db.events.append(("commit", ""))
        self.raw.commit()

    def rollback(self) -> None:
        self.db.rollbacks += 1
        self.db.events.append(("rollback", ""))
        self.raw.rollback()

    def close(self) -> None:
        self.closed = True
        self.db.open_connections -= 1
        self.raw.close()  # uncommitted work is discarded


class FakeMirrorDB:
    """A throwaway mirror database with DB-API connections."""

    def __init__(
        self,
        path: Path,
        database: str = mm.TARGET_DATABASE,
        schema_bytes: int = 0,
    ) -> None:
        self.path = str(path)
        self.database = database
        self.schema_bytes = schema_bytes
        self.fail_on: str | None = None
        # Raised instead of the default when ``fail_on`` matches (e.g. errno 1213).
        self.fail_exc: Exception | None = None
        # What ``SELECT GET_LOCK(...)`` answers (1 = acquired, 0 = held).
        self.lock_result: int | None = 1
        self.connections = 0
        self.open_connections = 0
        self.commits = 0
        self.rollbacks = 0
        self.statements: list[tuple[str, tuple]] = []
        self.events: list[tuple[str, str]] = []
        raw = sqlite3.connect(self.path)
        for stmt in _sqlite_ddl():
            raw.execute(stmt)
        raw.commit()
        raw.close()

    def connect(self) -> _FakeConn:
        """Open a new DB-API connection to the shared file."""
        self.connections += 1
        self.open_connections += 1
        return _FakeConn(self)

    def rows(self, table: str, where: str = "", params: tuple = ()) -> list[dict]:
        """Return committed rows only (read on a separate connection)."""
        raw = sqlite3.connect(self.path)
        raw.row_factory = sqlite3.Row
        clause = f" WHERE {where}" if where else ""  # test-only, fixed text
        sql = f"SELECT * FROM {table}{clause}"  # noqa: S608
        try:
            return [dict(r) for r in raw.execute(sql, params).fetchall()]
        finally:
            raw.close()

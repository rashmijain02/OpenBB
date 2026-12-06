"""Tests for the dry-run-by-default N-PORT DDL migration (#13).

Offline: the MySQL connection is a fake injected through ``connect``.
"""

from __future__ import annotations

import pytest
from openbb_sec.utils import nport_index
from portfolio_utils import migrate_sec_nport as mod


class _Cursor:
    def __init__(self, existing: set[str]):
        self.existing = existing
        self.executed: list[str] = []
        self._last: str | None = None

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if sql.startswith("SHOW TABLES LIKE"):
            self._last = params[0] if params and params[0] in self.existing else None
            return
        for table in mod.TABLES:
            if f"CREATE TABLE IF NOT EXISTS {table} " in sql:
                self.existing.add(table)

    def fetchone(self):
        return (self._last,) if self._last else None


class _Conn:
    def __init__(self, existing: set[str] | None = None):
        self.cur = _Cursor(existing or set())
        self.commits = 0
        self.closed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def _never_connect(_db):
    raise AssertionError("dry run must not connect")


def test_tables_and_ddl_come_from_nport_index():
    """Tables and ddl come from nport index."""
    assert mod.TABLES == (
        "sec_nport_filings",
        "sec_nport_holdings",
        "sec_nport_fund_map",
        "sec_nport_ingest_runs",
    )
    assert mod.DDL == nport_index.ALL_DDL
    for table, ddl in zip(mod.TABLES, mod.DDL):
        assert f"CREATE TABLE IF NOT EXISTS {table} " in ddl


def test_default_is_dry_run_prints_ddl_and_never_connects(capsys):
    """Default is dry run prints ddl and never connects."""
    rc = mod.run(["--database", "scratch_db"], connect=_never_connect)
    out = capsys.readouterr().out
    assert rc == 0
    assert "target database: scratch_db" in out
    assert out.count("CREATE TABLE IF NOT EXISTS") == 4
    assert "dry run" in out


def test_database_is_required():
    """Database is required."""
    with pytest.raises(SystemExit):
        mod.run([], connect=_never_connect)


def test_apply_with_yes_creates_missing_tables_only(capsys):
    """Apply with yes creates missing tables only."""
    conn = _Conn(existing={"sec_nport_filings"})
    rc = mod.run(
        ["--database", "scratch_db", "--apply", "--yes"], connect=lambda _db: conn
    )
    out = capsys.readouterr().out
    assert rc == 0
    creates = [s for s in conn.cur.executed if s.lstrip().startswith("CREATE")]
    assert len(creates) == 3
    assert not any("sec_nport_filings (" in s for s in creates)
    assert "sec_nport_filings already exists" in out
    assert conn.commits == 3
    assert conn.closed


def test_apply_never_alters_or_drops():
    """Apply never alters or drops."""
    conn = _Conn()
    mod.run(["--database", "d", "--apply", "--yes"], connect=lambda _db: conn)
    upper = " ".join(conn.cur.executed).upper()
    assert "DROP " not in upper and "ALTER " not in upper and "TRUNCATE" not in upper


def test_apply_aborts_when_confirmation_mismatches(monkeypatch):
    """Apply aborts when confirmation mismatches."""
    monkeypatch.setattr("builtins.input", lambda _p: "other_db")
    rc = mod.run(["--database", "scratch_db", "--apply"], connect=_never_connect)
    assert rc == 2


def test_apply_confirmed_by_typing_database_name(monkeypatch):
    """Apply confirmed by typing database name."""
    monkeypatch.setattr("builtins.input", lambda _p: "scratch_db")
    conn = _Conn()
    rc = mod.run(["--database", "scratch_db", "--apply"], connect=lambda _db: conn)
    assert rc == 0
    assert conn.cur.existing == set(mod.TABLES)


def test_apply_reports_failure_when_a_table_is_still_missing():
    """Apply reports failure when a table is still missing."""
    conn = _Conn()
    conn.cur.execute = (  # type: ignore[method-assign]
        lambda sql, params=None: conn.cur.executed.append(sql)
    )
    rc = mod.run(["--database", "d", "--apply", "--yes"], connect=lambda _db: conn)
    assert rc == 1

"""Shared migration helper: target resolution, dry-run, apply, version table."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import _migrate as m

MIG = m.Migration(
    name="demo",
    version="1",
    tables=(
        m.Table("t1", "CREATE TABLE IF NOT EXISTS t1 (id INT)"),
        m.Table("t2", "CREATE TABLE IF NOT EXISTS t2 (id INT)"),
    ),
    grants=lambda: "GRANT SELECT ON openbb_portfolio.t1 TO 'r';",
)


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        self.conn.log.append(sql)
        s = sql.strip().upper()
        if s.startswith("SELECT DATABASE"):
            self._row = (self.conn.database_name,)
        elif s.startswith("SELECT 1 FROM SCHEMA_MIGRATIONS"):
            self._row = (1,) if self.conn.applied else None
        elif s.startswith("INSERT"):
            self.conn.applied = True

    def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, database_name="openbb_portfolio", applied=False):
        self.database_name = database_name
        self.applied = applied
        self.log: list[str] = []
        self.closed = False
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def _no_connect(_db):
    raise AssertionError("dry run must not connect")


def test_resolve_target_accepts_only_openbb_portfolio():
    assert m.resolve_target("openbb_portfolio") == "openbb_portfolio"
    for bad in ("openbb_fmp_cache_test", "openbb_snaptrade_cache", "openbb_fmp_cache"):
        with pytest.raises(m.TargetRefused):
            m.resolve_target(bad)
    for bad in ("", "other", "OPENBB_PORTFOLIO ", "openbb_portfolio;drop"):
        with pytest.raises(m.TargetRefused):
            m.resolve_target(bad)


def test_resolve_target_custom_allowed_still_refuses_others():
    assert (
        m.resolve_target("openbb_snaptrade_cache", allowed="openbb_snaptrade_cache")
        == "openbb_snaptrade_cache"
    )
    with pytest.raises(m.TargetRefused):
        m.resolve_target("openbb_fmp_cache_test", allowed="openbb_snaptrade_cache")


def test_dry_run_prints_target_and_ddl_without_connecting():
    out: list[str] = []
    rc = m.run_migration(MIG, [], connect=_no_connect, out=out.append)
    text = "\n".join(out)
    assert rc == 0
    assert "target database: openbb_portfolio" in text
    assert "CREATE TABLE IF NOT EXISTS t1" in text
    assert "dry run" in text


@pytest.mark.parametrize(
    "db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache", "openbb_fmp_cache"]
)
def test_refused_target_never_connects(db):
    out: list[str] = []
    rc = m.run_migration(
        MIG, ["--database", db, "--apply", "--yes"], connect=_no_connect, out=out.append
    )
    assert rc == 2
    assert "refused" in "\n".join(out)


def test_emit_grants_prints_only_grants_and_never_connects():
    out: list[str] = []
    rc = m.run_migration(MIG, ["--emit-grants"], connect=_no_connect, out=out.append)
    assert rc == 0
    assert out == ["GRANT SELECT ON openbb_portfolio.t1 TO 'r';"]


def test_apply_requires_confirmation_unless_yes(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _p: "wrong")
    rc = m.run_migration(MIG, ["--apply"], connect=_no_connect, out=lambda _s: None)
    assert rc == 2


def test_apply_creates_tables_and_records_version():
    conn = FakeConn()
    rc = m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None
    )
    assert rc == 0
    creates = [s for s in conn.log if s.startswith("CREATE TABLE IF NOT EXISTS t")]
    assert len(creates) == 2
    assert any("schema_migrations" in s and "CREATE" in s.upper() for s in conn.log)
    assert any(s.strip().upper().startswith("INSERT") for s in conn.log)
    assert conn.closed


def test_select_database_checked_before_any_ddl():
    conn = FakeConn()
    m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None
    )
    assert conn.log[0].upper().startswith("SELECT DATABASE")


def test_database_mismatch_aborts_without_ddl():
    conn = FakeConn(database_name="openbb_fmp_cache_test")
    rc = m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None
    )
    assert rc == 2
    assert all(not s.upper().startswith(("CREATE", "INSERT")) for s in conn.log)
    assert conn.closed


def test_second_apply_is_noop():
    conn = FakeConn()
    m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None
    )
    first = len(conn.log)
    out: list[str] = []
    rc = m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    assert rc == 0
    second = conn.log[first:]
    assert not any(s.startswith("CREATE TABLE IF NOT EXISTS t") for s in second)
    assert not any(s.strip().upper().startswith("INSERT") for s in second)
    assert "already applied" in "\n".join(out)


def test_helper_never_imports_fmp_cached():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(m))
    names = [
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in (n.names if isinstance(n, ast.Import) else [n])
        if (n.module if isinstance(n, ast.ImportFrom) else a.name)
    ]
    assert not [n for n in names if "fmp_cached" in n]

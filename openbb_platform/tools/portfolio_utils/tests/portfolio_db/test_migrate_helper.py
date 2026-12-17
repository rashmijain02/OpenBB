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


def test_db_errors_exit_1_with_class_and_errno_only():
    pymysql = pytest.importorskip("pymysql")

    class Denied(FakeCursor):
        def execute(self, sql, params=None):
            if sql.strip().upper().startswith("SELECT 1 FROM SCHEMA_MIGRATIONS"):
                raise pymysql.err.OperationalError(
                    1142, "SELECT command denied to user 'secretuser'@'h'"
                )
            super().execute(sql, params)

    conn = FakeConn()
    conn.cursor = lambda: Denied(conn)
    out: list[str] = []
    rc = m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    text = "\n".join(out)
    assert rc == 1 and conn.closed
    assert "OperationalError" in text and "1142" in text
    assert "secretuser" not in text and "denied" not in text


def test_generic_mysql_error_without_errno_exit_1():
    pymysql = pytest.importorskip("pymysql")

    def boom(_d):
        raise pymysql.err.MySQLError("password=hunter2")

    out: list[str] = []
    assert m.run_migration(MIG, ["--apply", "--yes"], connect=boom, out=out.append) == 1
    assert "hunter2" not in "\n".join(out)


def test_two_phase_grants_option():
    mig = m.Migration(
        name="d",
        version="1",
        tables=MIG.tables,
        grants=lambda: "P1",
        table_grants=lambda: "P2",
    )
    for arg, want in (
        ("--emit-grants=roles", ["P1"]),
        ("--emit-grants=tables", ["P2"]),
    ):
        out: list[str] = []
        assert m.run_migration(mig, [arg], connect=_no_connect, out=out.append) == 0
        assert out == want
    out = []
    m.run_migration(mig, ["--emit-grants"], connect=_no_connect, out=out.append)
    text = "\n".join(out)
    assert "-- phase 1/2" in text and "-- phase 2/2" in text
    assert text.index("P1") < text.index("-- phase 2/2") < text.index("P2")


_ENV = {
    "PDP_PORTFOLIO_DB_HOST": "10.1.1.1",
    "PDP_PORTFOLIO_DB_PORT": "3307",
    "PDP_PORTFOLIO_DB_USER": "u1",
    "PDP_PORTFOLIO_DB_PASSWORD": "p1",
}


def _capture_connect(monkeypatch):
    pymysql = pytest.importorskip("pymysql")
    seen: dict = {}
    monkeypatch.setattr(pymysql, "connect", lambda **kw: seen.update(kw) or "conn")
    return seen


def test_default_connect_uses_component_prefix(monkeypatch):
    seen = _capture_connect(monkeypatch)
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)
    assert m.default_connect("openbb_portfolio") == "conn"
    assert (seen["host"], seen["port"], seen["user"], seen["password"]) == (
        "10.1.1.1",
        3307,
        "u1",
        "p1",
    )
    assert seen["database"] == "openbb_portfolio"


def test_default_connect_ignores_shared_db_env(monkeypatch):
    seen = _capture_connect(monkeypatch)
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    for k, v in {
        "DB_HOST": "h",
        "DB_USER": "x",
        "DB_PASSWORD": "y",
        "MYSQL_HOST": "h",
        "MYSQL_USER": "x",
        "MYSQL_PASSWORD": "y",
    }.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(m.MissingSettings):
        m.default_connect("openbb_portfolio")
    assert not seen


def test_connect_prefix_is_a_parameter(monkeypatch):
    seen = _capture_connect(monkeypatch)
    monkeypatch.setenv("PDP_MIRROR_DB_HOST", "m")
    monkeypatch.setenv("PDP_MIRROR_DB_USER", "mu")
    monkeypatch.setenv("PDP_MIRROR_DB_PASSWORD", "mp")
    m.default_connect("openbb_snaptrade_cache", env_prefix="PDP_MIRROR_DB_")
    assert seen["host"] == "m" and seen["user"] == "mu"


def test_shared_host_and_port_env_never_leak_into_component_settings(monkeypatch):
    seen = _capture_connect(monkeypatch)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_USER", "u1")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_PASSWORD", "p1")
    for k in ("PDP_PORTFOLIO_DB_HOST", "PDP_PORTFOLIO_DB_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DB_HOST", "shared-host")
    monkeypatch.setenv("DB_PORT", "9999")
    m.default_connect("openbb_portfolio")
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 3306)


class GuardCursor(FakeCursor):
    def execute(self, sql, params=None):
        if sql.startswith("SELECT 1 FROM information_schema"):
            self.conn.log.append(sql)
            self.conn.guard_params.append(params)
            self._row = (1,) if params in self.conn.present else None
            return
        super().execute(sql, params)


class GuardConn(FakeConn):
    def __init__(self, present=()):
        super().__init__()
        self.present = set(present)
        self.guard_params: list = []

    def cursor(self):
        return GuardCursor(self)


def test_table_guard_skips_statements_already_present():
    fk = m.Table(
        "fk_t2_x",
        "ALTER TABLE t2 ADD CONSTRAINT fk_t2_x FOREIGN KEY (x) REFERENCES t1 (id)",
        m.fk_guard("t2", "fk_t2_x"),
    )
    trg = m.trigger("trg_t2_bu", "t2", "UPDATE", "    SIGNAL SQLSTATE '45000';")
    mig = m.Migration(name="g", version="1", tables=(*MIG.tables, fk, trg))
    conn = GuardConn(present={("t2", "fk_t2_x")})
    out: list[str] = []
    rc = m.run_migration(
        mig, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    assert rc == 0
    assert not [s for s in conn.log if s.startswith("ALTER TABLE")]
    assert [s for s in conn.log if s.startswith("CREATE TRIGGER trg_t2_bu")]
    assert conn.guard_params == [("t2", "fk_t2_x"), ("trg_t2_bu",)]
    assert any("fk_t2_x already present" in ln for ln in out)
    assert MIG.tables[0].guard is None  # plain CREATE TABLE IF NOT EXISTS: no guard


def test_trigger_statement_shape_and_dry_run_delimiters():
    trg = m.trigger("trg_t1_bu", "t1", "UPDATE", "    SIGNAL SQLSTATE '45000';")
    assert trg.ddl == (
        "CREATE TRIGGER trg_t1_bu BEFORE UPDATE ON t1 FOR EACH ROW\n"
        "BEGIN\n    SIGNAL SQLSTATE '45000';\nEND"
    )
    assert "information_schema.TRIGGERS" in trg.guard[0]
    assert "TRIGGER_SCHEMA = DATABASE()" in trg.guard[0]
    mig = m.Migration(name="g", version="1", tables=(*MIG.tables, trg))
    out: list[str] = []
    m.run_migration(mig, [], connect=_no_connect, out=out.append)
    assert f"DELIMITER //\n{trg.ddl}//\nDELIMITER ;" in out

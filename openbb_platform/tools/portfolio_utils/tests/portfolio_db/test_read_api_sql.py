"""SQL repository and settings of the canonical read API (#1560).

SQL-text assertions only (no server): every table every query touches carries
an ``owner_id = %s`` predicate; the session is read-only and pinned to the
configured schema; settings come from ``PDP_PORTFOLIO_DB_*`` with no fallback.
"""

# ruff: noqa: D103, S105, S106
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db.read_api import (
    repository as repo_mod,
    settings as settings_mod,
)
from portfolio_utils.portfolio_db.read_api.errors import Unavailable

OWNER = "00000000-0000-4000-8000-000000000001"
ALIAS_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+([a-z_]+)\s+([a-z][a-z0-9]*)\b", re.IGNORECASE
)


def _owner_scoped(sql: str) -> list[str]:
    """Return aliases lacking an ``<alias>.owner_id = %s`` predicate."""
    missing = []
    for _table, alias in ALIAS_RE.findall(sql):
        if not re.search(rf"\b{alias}\.owner_id\s*=\s*%s", sql):
            missing.append(alias)
    return missing


def test_every_query_scopes_every_table_by_owner():
    assert repo_mod.QUERIES, "no queries registered"
    for name, sql in repo_mod.QUERIES.items():
        assert ALIAS_RE.findall(sql), name
        assert _owner_scoped(sql) == [], name


def test_as_known_at_statements_scope_every_table_and_alias_by_owner():
    """A19 (#1684): the 5.1/5.2 statements, every subquery alias included."""
    for name in ("activity_horizon", "activities_known"):
        sql = repo_mod.QUERIES[name]
        aliases = [alias for _t, alias in ALIAS_RE.findall(sql)]
        assert len(aliases) == len(set(aliases)), name  # one alias per table use
        assert _owner_scoped(sql) == [], name
        assert sql.count("%s") == len(repo_mod.ARGS[name]), name
        assert "%(" not in sql, name


def test_as_known_at_reads_no_status_no_counts_no_publish_time():
    """D1/3.3 (#1684): knowledge time is the interval timeline only."""
    known = repo_mod.QUERIES["activities_known"]
    assert "status" not in known and "published_at" not in known
    assert "generation_no" not in known and "observed_at <=" not in known
    assert "erased_counts" not in repo_mod.QUERIES["activity_horizon"]
    assert "t.erased_at" in repo_mod.QUERIES["activity_horizon"]


def test_named_parameters_are_bound_in_text_order():
    sql, names = repo_mod._positional("a = %(x)s AND b <= %(y)s OR c = %(x)s")
    assert (sql, names) == ("a = %s AND b <= %s OR c = %s", ("x", "y", "x"))


def test_checker_sees_multi_letter_aliases():
    bad = (
        "SELECT 1 FROM activities a WHERE a.owner_id = %s AND EXISTS (SELECT 1 "
        "FROM canonical_generation_intervals k1 WHERE k1.generation_id = 1)"
    )
    assert _owner_scoped(bad) == ["k1"]


def test_checker_catches_a_missing_owner_predicate():
    bad = "SELECT 1 FROM accounts a JOIN owners o ON o.id = a.owner_id WHERE a.owner_id = %s"
    assert _owner_scoped(bad) == ["o"]


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows: list = []

    def execute(self, sql, args=None):
        self.conn.log.append((sql, args))
        if sql == "SELECT DATABASE()":
            self._rows = [(self.conn.database,)]
        elif self.conn.fail_on and self.conn.fail_on in sql:
            raise OSError("synthetic outage 10.9.9.9 password=CANARY")
        else:
            self.description = (("id",),)
            self._rows = [("x",)]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    def __init__(self, database="openbb_portfolio", fail_on=None):
        self.database = database
        self.fail_on = fail_on
        self.log: list = []
        self.closed = False
        self.rolled_back = False

    def cursor(self):
        return _Cursor(self)

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        raise AssertionError("a reader never commits")

    def close(self):
        self.closed = True


def test_session_is_read_only_consistent_snapshot_and_closed():
    conn = _Conn()
    repo = repo_mod.PortfolioReadRepository(lambda: conn, "openbb_portfolio")
    with repo.session() as s:
        s.account(OWNER, "a")
    sqls = [sql for sql, _ in conn.log]
    assert sqls[0] == "SELECT DATABASE()"
    assert sqls[1] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
    assert sqls[2] == "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"
    assert conn.rolled_back and conn.closed
    for sql in sqls[3:]:
        assert sql.lstrip().upper().startswith("SELECT"), sql


def test_session_refuses_wrong_schema():
    conn = _Conn(database="openbb_fmp_cache_test")
    repo = repo_mod.PortfolioReadRepository(lambda: conn, "openbb_portfolio")
    with pytest.raises(Unavailable), repo.session():
        pass
    assert conn.closed


def test_db_error_becomes_unavailable_without_details(caplog):
    conn = _Conn(fail_on="FROM accounts")
    repo = repo_mod.PortfolioReadRepository(lambda: conn, "openbb_portfolio")
    with pytest.raises(Unavailable) as info, repo.session() as s:
        s.account(OWNER, "a")
    text = str(info.value) + repr(info.value.__cause__) + caplog.text
    assert "CANARY" not in text and "10.9.9.9" not in text
    assert info.value.__cause__ is None
    assert conn.closed


def test_connect_failure_is_unavailable():
    def boom():
        raise OSError("refused")

    repo = repo_mod.PortfolioReadRepository(boom, "openbb_portfolio")
    with pytest.raises(Unavailable), repo.session():
        pass


FULL = {
    "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
    "PDP_PORTFOLIO_DB_PORT": "34010",
    "PDP_PORTFOLIO_DB_USER": "reader",
    "PDP_PORTFOLIO_DB_PASSWORD": "synthetic",
    "PDP_PORTFOLIO_DB_NAME": "openbb_portfolio",
}


def test_settings_from_pdp_portfolio_env_only():
    cfg = settings_mod.ReaderSettings.from_env(FULL)
    assert (cfg.host, cfg.port, cfg.database) == (
        "127.0.0.1",
        34010,
        "openbb_portfolio",
    )
    assert "synthetic" not in repr(cfg)


@pytest.mark.parametrize("missing", sorted(FULL))
def test_every_setting_required_and_no_db_fallback(missing):
    env = {k: v for k, v in FULL.items() if k != missing}
    env.update(
        DB_HOST="h", DB_PORT="3306", DB_USER="u", DB_PASSWORD="p", DB_NAME="openbb_portfolio",
        MYSQL_HOST="h", MYSQL_PORT="3306", MYSQL_USER="u", MYSQL_PASSWORD="p",
        MYSQL_DATABASE="openbb_portfolio",
    )  # fmt: skip
    with pytest.raises(settings_mod.ReaderConfigError) as info:
        settings_mod.ReaderSettings.from_env(env)
    assert missing in str(info.value) and "synthetic" not in str(info.value)


@pytest.mark.parametrize(
    "name",
    [
        "openbb_fmp_cache_test",
        "openbb_fmp_cache",
        "openbb_snaptrade_cache",
        "mysql",
        "pdp_test_",
        "pdp_test_x;drop",
    ],
)
def test_settings_refuse_other_schemas(name):
    with pytest.raises(settings_mod.ReaderConfigError):
        settings_mod.ReaderSettings.from_env({**FULL, "PDP_PORTFOLIO_DB_NAME": name})


def test_settings_accept_throwaway_test_schema():
    cfg = settings_mod.ReaderSettings.from_env(
        {**FULL, "PDP_PORTFOLIO_DB_NAME": "pdp_test_ab12"}
    )
    assert cfg.database == "pdp_test_ab12"


@pytest.mark.parametrize("port", ["0", "abc", "70000"])
def test_settings_refuse_bad_port(port):
    with pytest.raises(settings_mod.ReaderConfigError):
        settings_mod.ReaderSettings.from_env({**FULL, "PDP_PORTFOLIO_DB_PORT": port})


READ_API = (
    Path(__file__).resolve().parents[2]
    / "portfolio_utils"
    / "portfolio_db"
    / "read_api"
)
FORBIDDEN = (
    "portfolio_utils.snaptrade",
    "snaptrade_client",
    "openbb_fmp_cached",
    "openbb_fmp",
    "requests",
    "httpx",
    "aiohttp",
    "urllib.request",
    "http.client",
    "socket",
    "portfolio_utils.db_target",
)


def _imports(path: Path) -> list[str]:
    names = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                parts = ["portfolio_utils", "portfolio_db", "read_api"]
                base = parts[: len(parts) - node.level + 1]
                mod = ".".join([*base, mod] if mod else base)
            names.append(mod)
    return names


def test_import_boundary_no_adapter_no_fmp_no_network():
    files = sorted(READ_API.glob("*.py"))
    assert len(files) >= 5
    bad = [
        (p.name, n)
        for p in files
        for n in _imports(p)
        if any(n == f or n.startswith(f + ".") for f in FORBIDDEN)
    ]
    assert bad == []


def test_boundary_checker_sees_relative_and_absolute_imports(tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text("import requests\nfrom portfolio_utils.snaptrade import client\n")
    assert _imports(probe) == ["requests", "portfolio_utils.snaptrade"]


def test_account_reads_exclude_excluded_accounts():
    for name in ("account", "accounts"):
        assert "a.lifecycle <> 'excluded'" in repo_mod.QUERIES[name], name

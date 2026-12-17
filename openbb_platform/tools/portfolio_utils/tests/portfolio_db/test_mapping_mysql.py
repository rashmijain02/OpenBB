"""MySQL mapping repository (#1611): fake-connection tests only, never a server.

The behaviour shared with the in-memory repository is the contract in
``mapping_contract.py`` (run live in ``test_mapping_repo_live.py``). These tests
pin what only the MySQL side has: target checks, owner predicates, parameterised
SQL, the unit of work, the locking read and the settings factory.
"""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

import ast
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    mapping as m,
    mapping_mysql as mm,
)
from portfolio_utils.portfolio_db._migrate import TargetMismatch, TargetRefused

OWNER = "00000000-0000-4000-8000-00000000000a"
CANARY = "canary-'; DROP TABLE x; --"
AT = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class IntegrityError(Exception):
    """Stands in for ``pymysql.err.IntegrityError`` (errno first)."""


class DataError(Exception):
    """Stands in for ``pymysql.err.DataError`` (errno first)."""


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.rows: list[tuple] = []
        self.rowcount = 1

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.conn.log.append((sql, tuple(params)))
        if self.conn.fail_with and self.conn.fail_on in sql:
            raise self.conn.fail_with
        if sql == "SELECT DATABASE()":
            self.rows = [(self.conn.database,)]
        elif sql.startswith("SELECT COALESCE(MAX(epoch)"):
            self.rows = [(7,)]
        else:
            self.rows = []
            self.rowcount = self.conn.rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeConn:
    def __init__(self, database="openbb_portfolio") -> None:
        self.database = database
        self.log: list[tuple[str, tuple]] = []
        self.fail_on = ""
        self.fail_with: BaseException | None = None
        self.rowcount = 1
        self.commits = self.rollbacks = self.begins = 0
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def begin(self) -> None:
        self.begins += 1

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def repo_with(*conns: FakeConn) -> mm.MySqlMappingRepository:
    pool = list(conns)
    targets: list[str] = []

    def connect(db: str) -> FakeConn:
        targets.append(db)
        return pool.pop(0)

    repo = mm.MySqlMappingRepository(connect=connect)
    repo.targets = targets  # type: ignore[attr-defined]
    return repo


def data_sql(conn: FakeConn) -> list[tuple[str, tuple]]:
    skip = ("SELECT DATABASE()", "SET SESSION TRANSACTION")
    return [(s, p) for s, p in conn.log if not s.startswith(skip)]


def rec(pid: str = "p1") -> m.DiscoveredAccount:
    return m.DiscoveredAccount(
        binding_id="00000000-0000-4000-8000-0000000000b1",
        provider_account_id=pid,
        connection_id=None,
        institution_name="Fidelity",
        masked_number="****1234",
        account_type=None,
        category=None,
        status=None,
    )


@pytest.mark.parametrize(
    "name", ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache", "x"]
)
def test_only_openbb_portfolio_is_a_target(name) -> None:
    with pytest.raises(TargetRefused):
        mm.MySqlMappingRepository(connect=lambda db: None, database=name)


def test_wrong_connected_database_is_refused_before_any_query() -> None:
    conn = FakeConn(database="openbb_fmp_cache_test")
    with pytest.raises(TargetMismatch):
        repo_with(conn).list_accounts(OWNER)
    assert [s for s, _ in conn.log] == ["SELECT DATABASE()"]
    assert conn.closed


def test_every_statement_is_owner_scoped_and_parameterised() -> None:
    conns = [FakeConn() for _ in range(20)]
    repo = repo_with(*conns)
    hostile = rec(CANARY)
    calls = [
        lambda: repo.list_accounts(OWNER),
        lambda: repo.list_discoveries(OWNER),
        lambda: repo.list_rejections(OWNER),
        lambda: repo.list_links(OWNER),
        lambda: repo.list_review_items(OWNER),
        lambda: repo.list_decisions(OWNER),
        lambda: repo.add_discovery(OWNER, hostile),
        lambda: repo.add_rejection(OWNER, m.Rejection(CANARY, CANARY, "x")),
        lambda: repo.close_link(OWNER, CANARY, AT, "excluded"),
        lambda: repo.resolve_review_item(OWNER, CANARY, CANARY),
        lambda: repo.append_decision(
            m.MappingDecision(
                CANARY, OWNER, CANARY, "exclude", "owner", AT, None, None, ()
            )
        ),
    ]
    for call in calls:
        call()
    statements = [entry for c in conns for entry in data_sql(c)]
    assert statements
    for sql, params in statements:
        assert CANARY not in sql
        assert re.search(r"\bowner_id\b", sql), sql
        assert OWNER in params, sql


def test_reads_are_limited_to_snaptrade_links() -> None:
    conn = FakeConn()
    repo_with(conn).list_links(OWNER)
    ((sql, _),) = data_sql(conn)
    assert "source_kind = 'snaptrade'" in sql
    assert "ORDER BY link_seq" in sql


def test_append_decision_writes_reconciliation_row_with_current_epoch() -> None:
    conn = FakeConn()
    dec = m.MappingDecision(
        "d1", OWNER, "snaptrade:b:p1", "include_new", "owner", AT, "a1", "i1", ()
    )
    repo_with(conn).append_decision(dec)
    sqls = data_sql(conn)
    assert sqls[0][0].startswith("SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs")
    recon = next(p for s, p in sqls if "INTO reconciliation_decisions" in s)
    assert recon[0] == "d1" and OWNER in recon and 7 in recon
    assert "accepted" in recon
    assert any("INTO account_mapping_decisions" in s for s, _ in sqls)
    assert conn.commits == 2  # after the target check, then the write


def test_exclude_decision_is_a_rejected_outcome() -> None:
    conn = FakeConn()
    dec = m.MappingDecision("d1", OWNER, "k", "exclude", "owner", AT, None, None, ())
    repo_with(conn).append_decision(dec)
    recon = next(p for s, p in data_sql(conn) if "INTO reconciliation_decisions" in s)
    assert "rejected" in recon


def test_non_owner_decision_is_refused_before_sql() -> None:
    conn = FakeConn()
    dec = m.MappingDecision("d1", OWNER, "k", "exclude", "system", AT, None, None, ())
    with pytest.raises(m.MappingError) as info:
        repo_with(conn).append_decision(dec)
    assert info.value.reason == "owner_decision_required"
    assert data_sql(conn) == []


def test_unit_of_work_uses_one_connection_and_commits_once() -> None:
    conn = FakeConn()
    repo = repo_with(conn)
    with repo.transaction():
        repo.lock_owner(OWNER)
        repo.list_accounts(OWNER)
        repo.add_rejection(OWNER, m.Rejection("k", "p", "r"))
    assert repo.targets == ["openbb_portfolio"]  # type: ignore[attr-defined]
    assert (conn.begins, conn.commits, conn.rollbacks) == (1, 2, 0)
    assert any("READ COMMITTED" in s for s, _ in conn.log)
    assert conn.closed


def test_lock_owner_is_a_locking_read_on_the_owners_bindings() -> None:
    """Bindings exist before any discovery (FK), so the lock never misses."""
    conn = FakeConn()
    repo = repo_with(conn)
    with repo.transaction():
        repo.lock_owner(OWNER)
    ((sql, params),) = data_sql(conn)
    assert sql.startswith("SELECT id FROM connector_bindings WHERE owner_id = %s")
    assert sql.endswith("FOR UPDATE")
    assert params == (OWNER,)


def test_lock_owner_outside_a_unit_of_work_is_refused() -> None:
    with pytest.raises(m.MappingError) as info:
        repo_with().lock_owner(OWNER)
    assert info.value.reason == "lock_needs_transaction"


def test_failure_rolls_back_and_closes() -> None:
    conn = FakeConn()
    repo = repo_with(conn)
    with pytest.raises(RuntimeError), repo.transaction():
        repo.add_rejection(OWNER, m.Rejection("k", "p", "r"))
        raise RuntimeError("boom")
    assert conn.rollbacks == 1 and conn.closed
    assert conn.commits == 1  # only the pre-transaction check, never the work


@pytest.mark.parametrize(
    ("errno", "call", "reason"),
    [
        (1062, "account", "account_exists"),
        (1452, "account", "reference_not_found"),
        (1062, "link", "link_conflict"),
        (1406, "account", "value_too_long"),
        (1062, "item", "review_item_exists"),
    ],
)
def test_integrity_errors_become_reason_codes(errno, call, reason) -> None:
    conn = FakeConn()
    conn.fail_on = "INSERT INTO"
    kind = DataError if errno == 1406 else IntegrityError
    conn.fail_with = kind(errno, f"Duplicate entry '{CANARY}'")
    repo = repo_with(conn)
    with pytest.raises(m.MappingError) as info:
        if call == "account":
            repo.add_account(
                m.CanonicalAccount("a1", OWNER, "h1", "investment", "F", "L", "USD")
            )
        elif call == "item":
            repo.add_review_item(
                m.ReviewItem("i1", OWNER, "k", "mapping_required", (), AT)
            )
        else:
            repo.add_link(
                m.SourceLink("l1", OWNER, None, "k", "b", "r", "excluded", "d", AT)
            )
    assert info.value.reason == reason
    assert CANARY not in str(info.value)
    assert conn.rollbacks == 1


@pytest.mark.parametrize(
    ("method", "reason"),
    [
        ("close_link", "link_not_found"),
        ("resolve_review_item", "review_item_not_found"),
    ],
)
def test_missing_rows_are_reported_by_reason(method, reason) -> None:
    conn = FakeConn()
    conn.rowcount = 0
    repo = repo_with(conn)
    with pytest.raises(m.MappingError) as info:
        if method == "close_link":
            repo.close_link(OWNER, "l1", AT, "excluded")
        else:
            repo.resolve_review_item(OWNER, "i1", "d1")
    assert info.value.reason == reason


def test_datetimes_are_stored_as_naive_utc() -> None:
    conn = FakeConn()
    repo_with(conn).add_link(
        m.SourceLink("l1", OWNER, None, "k", "b", "r", "excluded", "d", AT)
    )
    ((_, params),) = data_sql(conn)
    stamps = [p for p in params if isinstance(p, datetime)]
    assert stamps == [datetime(2026, 12, 17, 12, 0)]


# -- settings and factory ------------------------------------------------------


def test_factory_fails_closed_without_settings() -> None:
    assert mm.mapping_engine_from_env({}) is None
    assert mm.mapping_engine_from_env({"PDP_PORTFOLIO_DB_USER": "u"}) is None
    assert mm.mapping_engine_from_env({"PDP_PORTFOLIO_DB_PASSWORD": "p"}) is None


def test_factory_builds_a_mysql_engine_without_connecting() -> None:
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("factory connected")

    env = {
        "PDP_PORTFOLIO_DB_USER": "u",
        "PDP_PORTFOLIO_DB_PASSWORD": "p",
        "PDP_MAPPING_HOUSEHOLD_ID": "00000000-0000-4000-8000-0000000000c1",
    }
    eng = mm.mapping_engine_from_env(env, connect=connect)
    assert isinstance(eng, m.MappingEngine)
    assert isinstance(
        eng._repo, mm.MySqlMappingRepository
    )  # pylint: disable=protected-access
    assert (
        eng._household == env["PDP_MAPPING_HOUSEHOLD_ID"]
    )  # pylint: disable=protected-access


def test_factory_refuses_a_malformed_household() -> None:
    env = {
        "PDP_PORTFOLIO_DB_USER": "u",
        "PDP_PORTFOLIO_DB_PASSWORD": "p",
        "PDP_MAPPING_HOUSEHOLD_ID": CANARY,
    }
    assert mm.mapping_engine_from_env(env, connect=lambda db: None) is None


def test_module_never_imports_the_snaptrade_adapter() -> None:
    tree = ast.parse(Path(mm.__file__).read_text(encoding="utf-8"))
    names = [
        n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    ] + [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [n for n in names if "snaptrade" in n and "snaptrade_cache" not in n]
    assert not [n for n in names if "fmp_cached" in n]


def test_resolve_only_moves_an_open_item() -> None:
    conn = FakeConn()
    repo_with(conn).resolve_review_item(OWNER, "i1", "d1")
    ((sql, _),) = data_sql(conn)
    assert sql.endswith("WHERE owner_id = %s AND id = %s AND status = 'open'")

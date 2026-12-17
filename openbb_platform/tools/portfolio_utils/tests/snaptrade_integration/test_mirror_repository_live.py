"""FS-013 (#1554): the mirror repository against a THROWAWAY MySQL with the real DDL.

Opt-in like ``test_mirror_triggers_live.py``: skipped unless
``PDP_DDL_SMOKE_HOST/PORT/USER/PASSWORD`` point at a loopback, non-3306 server
(e.g. ``docker run -p 127.0.0.1:34001:3306 mysql:8.4``). It creates and drops
``openbb_snaptrade_cache`` there, applies the FS-010 tables and triggers in
strict mode with foreign keys on, and proves: the atomic batch commit, rollback
on a late failure, frozen committed batches, and rebuild from payloads (AT-29).
"""

# pylint: disable=redefined-outer-name
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import pytest
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm
from portfolio_utils.snaptrade_cache.repository import (
    FetchCompleteness,
    MirrorRepository,
    MirrorWriteError,
    Page,
    StoragePolicy,
)

pymysql = pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration

DB = mm.TARGET_DATABASE
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
FIXTURES = Path(__file__).resolve().parents[1] / "snaptrade" / "fixtures"
BINDING = "11111111-1111-4111-8111-111111111111"


def _settings() -> dict:
    host = os.environ.get("PDP_DDL_SMOKE_HOST")
    port = os.environ.get("PDP_DDL_SMOKE_PORT")
    user = os.environ.get("PDP_DDL_SMOKE_USER")
    password = os.environ.get("PDP_DDL_SMOKE_PASSWORD")
    if not (host and port and user and password is not None):
        pytest.skip("PDP_DDL_SMOKE_* not set (opt-in throwaway MySQL)")
    if host not in LOOPBACK:
        pytest.fail("refusing: PDP_DDL_SMOKE_HOST must be loopback")
    if int(port) == 3306:
        pytest.fail("refusing: PDP_DDL_SMOKE_PORT must not be 3306")
    return {"host": host, "port": int(port), "user": user, "password": password}


@pytest.fixture(scope="module")
def _pymysql_guard_lifted():
    """Lift the suite-wide pymysql guard for this module only (loopback only)."""
    cls = pymysql.connections.Connection
    guarded = cls.__init__
    original = getattr(guarded, "_fmp_guard_original", guarded)
    cls.__init__ = original  # type: ignore[method-assign]
    try:
        yield
    finally:
        cls.__init__ = guarded  # type: ignore[method-assign]


@pytest.fixture(scope="module")
def cfg(_pymysql_guard_lifted):
    cfg = _settings()
    admin = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True)
    cur = admin.cursor()
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    cur.execute(f"CREATE DATABASE {DB} CHARACTER SET utf8mb4")
    cur.execute(f"USE {DB}")
    cur.execute("SELECT @@SESSION.sql_mode")
    assert "STRICT_TRANS_TABLES" in cur.fetchone()[0]
    for stmt in mm.statements():
        cur.execute(stmt.sql)
    yield cfg
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    admin.close()


class _Keys:
    def __init__(self) -> None:
        self._enc, self._addr = os.urandom(32), os.urandom(32)

    def active_key_id(self) -> str:
        return "live1"

    def encryption_key(self, key_id: str) -> bytes:
        return self._enc

    def addressing_key(self) -> bytes:
        return self._addr


class _FailingCursor:
    def __init__(self, cur, needle):
        self._cur, self._needle = cur, needle

    def execute(self, sql, params=()):
        if self._needle in sql:
            raise pymysql.err.OperationalError(9999, "injected late failure")
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _FailingConn:
    def __init__(self, conn, needle):
        self._conn, self._needle = conn, needle

    def cursor(self):
        return _FailingCursor(self._conn.cursor(), self._needle)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture(scope="module")
def connect(cfg):
    def _connect():
        return pymysql.connect(**cfg, database=DB, charset="utf8mb4", autocommit=False)

    return _connect


@pytest.fixture(scope="module")
def keys():
    return _Keys()


@pytest.fixture(scope="module")
def repo(connect, keys):
    return MirrorRepository(connect, keys, StoragePolicy(capacity_bytes=10**12))


def _query(connect, sql, params=()):
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


def _load(rel: str):
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"), parse_float=Decimal)


def _run(repo):
    return repo.start_sync_run(
        binding_id=BINDING,
        consent_policy_id="22222222-2222-4222-8222-222222222222",
        policy_epoch=1,
        requested_by="owner",
        scope={"resources": ["positions_all", "balances_v2"]},
    )


def _positions(repo, run_id, account):
    return repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id=account,
        resource="positions_all",
        pages=[
            Page(body=_load("positions/positions_all.json"), operation="get_positions")
        ],
        completeness=FetchCompleteness(complete=True, expected_pages=1),
        schema_version="snaptrade-openapi-test",
        adapter_version="fs-007/test",
    )


def test_atomic_batch_commit_against_real_ddl(repo, connect):
    run_id = _run(repo)
    result = _positions(repo, run_id, "acct-live-1")
    assert result.success and result.row_count > 0
    ((state, rows, committed, sha),) = _query(
        connect,
        "SELECT completion_state, row_count, committed_at, content_sha256 "
        "FROM source_snapshot_batches WHERE id = %s",
        (result.batch_id,),
    )
    assert state == "complete" and committed is not None and sha
    ((n,),) = _query(
        connect,
        "SELECT COUNT(*) FROM source_position_snapshots WHERE batch_id = %s",
        (result.batch_id,),
    )
    assert n == rows == result.row_count
    ((cov,),) = _query(
        connect,
        "SELECT state FROM source_fetch_coverage WHERE batch_id = %s",
        (result.batch_id,),
    )
    assert cov == "complete"
    bal = repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id="00000000-0000-4000-8000-000000000104",
        resource="balances_v2",
        pages=[
            Page(
                body=_load("balances_v2/balances_v2_cash_only_multicurrency.json"),
                operation="get_balances",
            )
        ],
        completeness=FetchCompleteness(complete=True, expected_pages=1),
        schema_version="snaptrade-openapi-test",
        adapter_version="fs-007/test",
    )
    assert bal.success
    assert repo.complete_sync_run(run_id) == "complete"


@pytest.mark.parametrize(
    "needle",
    ["INSERT INTO source_fetch_coverage", "UPDATE source_snapshot_batches"],
)
def test_late_failure_rolls_back_everything(connect, keys, needle):
    failing = MirrorRepository(
        lambda: _FailingConn(connect(), needle), keys, StoragePolicy(10**12)
    )
    run_id = _run(failing)
    before = {
        t: _query(connect, f"SELECT COUNT(*) FROM {t}")[0][0]  # noqa: S608
        for t in (
            "source_snapshot_batches",
            "source_payload_observations",
            "source_position_snapshots",
            "source_fetch_coverage",
        )
    }
    with pytest.raises(MirrorWriteError):
        _positions(failing, run_id, f"acct-fail-{needle[:6]}")
    for table, count in before.items():
        sql = f"SELECT COUNT(*) FROM {table}"  # noqa: S608 - fixed table names
        assert _query(connect, sql)[0][0] == count, table


def test_partial_set_is_incomplete_against_real_ddl(repo, connect):
    run_id = _run(repo)
    result = repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id="acct-partial",
        resource="positions_all",
        pages=[
            Page(body=_load("positions/positions_all.json"), operation="get_positions")
        ],
        completeness=FetchCompleteness(complete=True, expected_pages=3),
        schema_version="s",
        adapter_version="a",
    )
    assert result.completion_state == "incomplete"
    ((n,),) = _query(
        connect,
        "SELECT COUNT(*) FROM source_position_snapshots WHERE batch_id = %s",
        (result.batch_id,),
    )
    assert n == 0


def test_committed_batch_is_frozen_by_triggers(repo, connect):
    result = _positions(repo, _run(repo), "acct-frozen")
    conn = connect()
    try:
        cur = conn.cursor()
        with pytest.raises(pymysql.err.OperationalError) as err:
            cur.execute(
                "INSERT INTO source_position_snapshots (batch_id, "
                "remote_instrument_id, units_state, price_state, "
                "cost_basis_reported_state, cost_basis_semantics, currency, "
                "absent_fields) VALUES (%s, 'x', 'absent', 'absent', 'absent', "
                "'unknown', 'USD', '[]')",
                (result.batch_id,),
            )
        assert err.value.args[0] == 1644
        with pytest.raises(pymysql.err.OperationalError):
            cur.execute(
                "UPDATE source_snapshot_batches SET row_count = 0 WHERE id = %s",
                (result.batch_id,),
            )
        conn.rollback()
    finally:
        conn.close()


def test_rebuild_from_payloads_matches_stored_rows(repo, connect):
    result = _positions(repo, _run(repo), "acct-rebuild")
    rebuilt = repo.rebuild(result.batch_id)
    assert rebuilt.matches_stored
    stored = sorted(
        (rid, disc, units)
        for rid, disc, units in _query(
            connect,
            "SELECT remote_instrument_id, position_discriminator, units "
            "FROM source_position_snapshots WHERE batch_id = %s",
            (result.batch_id,),
        )
    )
    got = sorted(
        (r["remote_instrument_id"], r["position_discriminator"], r["units"])
        for r in rebuilt.rows
    )
    assert got == stored  # exact DECIMAL round trip
    run2 = _run(repo)
    again = repo.rebuild_into_new_batch(result.batch_id, run2)
    assert again.success and again.payloads_new == 0
    shas = dict(
        _query(
            connect,
            "SELECT id, content_sha256 FROM source_snapshot_batches "
            "WHERE id IN (%s, %s)",
            (result.batch_id, again.batch_id),
        )
    )
    assert shas[result.batch_id] == shas[again.batch_id]


def test_payloads_are_ciphertext_at_rest(repo, connect):
    rows = _query(connect, "SELECT ciphertext FROM source_payloads")
    assert rows
    for (blob,) in rows:
        assert b"CNRYX" not in blob and b"987654.321" not in blob


def test_identical_page_after_erasure_is_stored_fresh_against_real_ddl(repo, connect):
    body = _load("positions/positions_all.json")
    body["zz_erasure_probe"] = "fs-013-erasure"  # a payload no other test shares

    def write():
        return repo.write_batch(
            _run(repo),
            binding_id=BINDING,
            remote_account_id="acct-erasure",
            resource="positions_all",
            pages=[Page(body=body, operation="get_positions")],
            completeness=FetchCompleteness(complete=True, expected_pages=1),
            schema_version="snaptrade-openapi-test",
            adapter_version="fs-007/test",
        )

    first = write()
    ((payload_id,),) = _query(
        connect,
        "SELECT payload_id FROM source_payload_observations WHERE batch_id = %s",
        (first.batch_id,),
    )
    conn = connect()
    try:  # erasure as the owner-run job does it: tombstone, empty ciphertext
        cur = conn.cursor()
        cur.execute(
            "UPDATE source_payloads SET ciphertext = '', erased_at = NOW(6) "
            "WHERE id = %s",
            (payload_id,),
        )
        conn.commit()
    finally:
        conn.close()
    second = write()
    assert second.payloads_new == 1 and second.payloads_reused == 0
    linked = _query(
        connect,
        "SELECT o.payload_id, p.erased_at FROM source_payload_observations o "
        "JOIN source_payloads p ON p.id = o.payload_id WHERE o.batch_id = %s",
        (second.batch_id,),
    )
    assert len(linked) == 1 and linked[0][0] != payload_id and linked[0][1] is None
    assert repo.rebuild(second.batch_id).matches_stored
    third = write()
    assert third.payloads_reused == 1 and third.payloads_new == 0

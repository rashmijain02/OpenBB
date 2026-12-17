"""FS-024 (#1565): shadow sync against a THROWAWAY MySQL with the real FS-010 DDL.

Opt-in like ``test_mirror_repository_live.py``: skipped unless
``PDP_DDL_SMOKE_HOST/PORT/USER/PASSWORD`` point at a loopback, non-3306 server
(e.g. ``docker run --rm -p 127.0.0.1:34017:3306 mysql:8.4``). It creates and
drops ``openbb_snaptrade_cache`` there. SnapTrade is never contacted: the
transport is the synthetic routing fake. Proves on InnoDB: the locking
single-flight claim under real concurrency, a full shadow run with watermark
and no-change receipts, and a kill-switch stop that commits no partial batch.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import os
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db.mapping import MappingEngine
from portfolio_utils.snaptrade import sync as sync_mod
from portfolio_utils.snaptrade.sync import MappingEngineScope, ShadowSync, SyncConfig
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm
from portfolio_utils.snaptrade_cache.repository import (
    MirrorError,
    MirrorRepository,
    StoragePolicy,
)

from ..snaptrade.test_shadow_sync import A101, NOW, OWNER, Keys, World

pymysql = pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration

DB = mm.TARGET_DATABASE
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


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
def connect(_pymysql_guard_lifted):
    cfg = _settings()
    admin = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True)
    cur = admin.cursor()
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    cur.execute(f"CREATE DATABASE {DB} CHARACTER SET utf8mb4")
    cur.execute(f"USE {DB}")
    for stmt in mm.statements():
        cur.execute(stmt.sql)

    def _connect():
        return pymysql.connect(**cfg, database=DB, charset="utf8mb4", autocommit=False)

    yield _connect
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    admin.close()


def _query(connect, sql, params=()):
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


@pytest.fixture
def world(tmp_path: Path, connect) -> World:
    w = World(tmp_path)
    w.mirror = MirrorRepository(connect, Keys(), StoragePolicy(10**12))
    w.sync = ShadowSync(
        w.reader,
        w.mirror,
        w.control,
        MappingEngineScope(MappingEngine(w.mapping)),
        config=SyncConfig(page_size=4),
        clock=lambda: NOW,
        locks=sync_mod._BindingLocks(),
    )
    return w


def test_concurrent_claims_admit_exactly_one_run(connect):
    repo = MirrorRepository(connect, Keys(), StoragePolicy(10**12))
    binding = "44444444-4444-4444-8444-444444444444"
    barrier = threading.Barrier(4)
    won: list[str] = []
    lost: list[str] = []

    def claim():
        barrier.wait()
        try:
            won.append(
                repo.claim_sync_run(
                    binding_id=binding,
                    consent_policy_id="c",
                    policy_epoch=1,
                    requested_by="schedule",
                    scope={},
                )
            )
        except MirrorError as exc:  # in_flight, or a lost deadlock (rolled back)
            lost.append(exc.error_class or "")

    threads = [threading.Thread(target=claim) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1 and len(lost) == 3
    rows = _query(
        connect,
        "SELECT state FROM source_sync_runs WHERE binding_id = %s",
        (binding,),
    )
    assert rows == (("fetching",),)


def test_full_shadow_run_then_no_change_on_real_ddl(world, connect):
    report = world.sync.run(world.job())
    assert report.outcome == "complete"
    ((state,),) = _query(
        connect, "SELECT state FROM source_sync_runs WHERE id = %s", (report.run_id,)
    )
    assert state == "complete"
    ((through,),) = _query(
        connect,
        "SELECT complete_through FROM source_fetch_coverage WHERE sync_run_id = %s "
        "AND resource = 'transactions' AND remote_account_id = %s",
        (report.run_id, A101),
    )
    assert through == NOW.date() - timedelta(days=1)
    ((batches,),) = _query(connect, "SELECT COUNT(*) FROM source_snapshot_batches")
    again = world.sync.run(world.job(("positions",)))
    assert again.outcome == "complete" and again.counters["no_change"] == 2
    ((after,),) = _query(connect, "SELECT COUNT(*) FROM source_snapshot_batches")
    assert after == batches


def test_kill_switch_between_pages_on_real_ddl(world, connect):
    def pause(query):
        if query.get("offset") == "0":
            world.control.pause(OWNER, "snaptrade")

    world.transport.hooks["/transactions"] = pause
    report = world.sync.run(world.job())
    assert report.outcome == "paused"
    rows = _query(
        connect,
        "SELECT COUNT(*) FROM source_fetch_coverage WHERE sync_run_id = %s "
        "AND resource = 'transactions'",
        (report.run_id,),
    )
    assert rows == ((0,),)
    open_batches = _query(
        connect,
        "SELECT COUNT(*) FROM source_snapshot_batches WHERE sync_run_id = %s "
        "AND (committed_at IS NULL OR completion_state <> 'complete')",
        (report.run_id,),
    )
    assert open_batches == ((0,),)

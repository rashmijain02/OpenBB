"""FS-036 (#1577): stuck-run recovery and scheduling against a THROWAWAY MySQL.

Opt-in like ``test_shadow_sync_live.py`` (same ``PDP_DDL_SMOKE_*`` loopback,
non-3306 guard; e.g. ``docker run --rm -p 127.0.0.1:34036:3306 mysql:8.4``).
SnapTrade is never contacted: the transport is the synthetic routing fake.
Proves on InnoDB, with the worker's own 30-minute stuck timeout:

* a run quiet for 29 minutes is never taken over; past 30 minutes exactly one
  of many concurrent claimers takes it over (``GET_LOCK`` + locking read);
* the taken-over run can never write again (no double run);
* a watchdog stop keeps committed batches and frees the binding at once;
* the worker skips (``in_flight``) a held binding, backs off, and recovers
  through the mirror takeover once the holder is stuck.
"""

# pylint: disable=redefined-outer-name,protected-access,unused-import
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D101, D102, D103, D107, F401, F811
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db.mapping import MappingEngine
from portfolio_utils.snaptrade import (
    schedule as sch,
    sync as sync_mod,
    worker as w,
)
from portfolio_utils.snaptrade.sync import MappingEngineScope, ShadowSync, SyncConfig
from portfolio_utils.snaptrade_cache.repository import (
    MirrorError,
    MirrorRepository,
    StoragePolicy,
)

from ..snaptrade.test_connector_worker import CRED_REF
from ..snaptrade.test_shadow_sync import A101, BINDING, NOW, OWNER, Keys, World
from .test_shadow_sync_live import _pymysql_guard_lifted, _query, connect

pymysql = pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration

STUCK = int(sch.STUCK_AFTER.total_seconds())
ALL = ("accounts", "balances", "positions", "transactions")


def _repo(connect) -> MirrorRepository:
    return MirrorRepository(connect.writer, Keys(), StoragePolicy(10**12))


def _claim(repo: MirrorRepository, binding: str) -> str:
    return repo.claim_sync_run(
        binding_id=binding,
        consent_policy_id="c",
        policy_epoch=1,
        requested_by="schedule",
        scope={},
        stale_after_seconds=STUCK,
    )


def _age(connect, run_id: str, minutes: float) -> None:
    """Pretend the run's last heartbeat was ``minutes`` ago (admin only)."""
    beat = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE source_sync_runs SET heartbeat_at = %s WHERE id = %s",
            (beat.strftime("%Y-%m-%d %H:%M:%S.%f"), run_id),
        )
        conn.commit()
    finally:
        conn.close()


def _state(connect, run_id: str) -> tuple:
    ((state, error),) = _query(
        connect,
        "SELECT state, error_class FROM source_sync_runs WHERE id = %s",
        (run_id,),
    )
    return state, error


def test_a_quiet_run_is_not_stuck_before_30_minutes(connect):
    repo = _repo(connect)
    binding = "66666666-6666-4666-8666-666666666601"
    held = _claim(repo, binding)
    _age(connect, held, 29)
    with pytest.raises(MirrorError) as err:
        _claim(repo, binding)
    assert err.value.error_class == "in_flight"
    assert _state(connect, held) == ("fetching", None)


def test_a_stuck_run_is_taken_over_by_exactly_one_concurrent_claimer(connect):
    repo = _repo(connect)
    binding = "66666666-6666-4666-8666-666666666602"
    stuck = _claim(repo, binding)
    _age(connect, stuck, 31)
    barrier = threading.Barrier(8)
    won: list[str] = []
    lost: list[str] = []

    def claim():
        barrier.wait()
        try:
            won.append(_claim(repo, binding))
        except MirrorError as exc:
            lost.append(exc.error_class or "")

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1 and set(lost) == {"in_flight"} and len(lost) == 7
    assert _state(connect, stuck) == ("failed", "abandoned")
    rows = _query(
        connect,
        "SELECT COUNT(*) FROM source_sync_runs WHERE binding_id = %s "
        "AND state IN ('fetching', 'validating')",
        (binding,),
    )
    assert rows == ((1,),)


def test_the_taken_over_run_can_never_write_again(connect):
    repo = _repo(connect)
    binding = "66666666-6666-4666-8666-666666666603"
    stuck = _claim(repo, binding)
    _age(connect, stuck, 31)
    _claim(repo, binding)
    with pytest.raises(MirrorError) as beat:
        repo.heartbeat(stuck)
    assert beat.value.error_class == "run_state"
    with pytest.raises(MirrorError) as write:
        repo.record_observation(
            stuck,
            binding_id=binding,
            remote_account_id="*",
            resource="accounts",
            pages=[],
            state="verified_empty",
            schema_version="snaptrade-openapi-pinned",
        )
    assert write.value.error_class == "run_state"
    assert _query(
        connect,
        "SELECT COUNT(*) FROM source_fetch_coverage WHERE sync_run_id = %s",
        (stuck,),
    ) == ((0,),)


@pytest.fixture
def world(tmp_path: Path, connect) -> World:
    wd = World(tmp_path)
    wd.mirror = _repo(connect)
    wd.sync = ShadowSync(
        wd.reader,
        wd.mirror,
        wd.control,
        MappingEngineScope(MappingEngine(wd.mapping)),
        config=SyncConfig(page_size=4, stale_after_seconds=STUCK),
        clock=lambda: NOW,
        locks=sync_mod._BindingLocks(),
    )
    return wd


class StuckAfter:
    def __init__(self, n: int) -> None:
        self.n, self.checks = n, 0

    def stop_reason(self):
        self.checks += 1
        return "stuck" if self.checks > self.n else None

    def progress(self):
        pass


def test_watchdog_stop_keeps_committed_batches_and_frees_the_binding(world, connect):
    report = world.sync.run(world.job(), watchdog=StuckAfter(4))
    assert (report.outcome, report.reason) == ("failed", "stuck")
    assert _state(connect, report.run_id) == ("failed", "stuck")
    ((kept,),) = _query(
        connect,
        "SELECT COUNT(*) FROM source_snapshot_batches WHERE sync_run_id = %s "
        "AND committed_at IS NOT NULL",
        (report.run_id,),
    )
    assert kept >= 1
    assert _query(
        connect,
        "SELECT COUNT(*) FROM source_snapshot_batches WHERE sync_run_id = %s "
        "AND committed_at IS NULL",
        (report.run_id,),
    ) == ((0,),)
    again = world.sync.run(world.job())  # no 30-minute wait: the run is closed
    assert again.outcome == "complete"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self):
        return self.now


def _worker(world, tmp_path, clock) -> w.ConnectorWorker:
    cfg = w.WorkerConfig(
        enabled=True,
        owner_id=OWNER,
        resources=ALL,
        state_dir=tmp_path / "state",
        credential_ref=CRED_REF,  # matches the shadow-sync binding (#1579)
        erasure_ledger=os.environ["PDP_ERASURE_LEDGER"],  # empty ledger (FS-039)
    )
    return w.ConnectorWorker(
        cfg,
        control=world.control,
        sync=world.sync.run,
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(cfg.state_dir / "schedule.json"),
        rng=lambda: 1.0,
    )


def test_worker_backs_off_while_held_then_recovers_a_stuck_holder(
    world, connect, tmp_path
):
    holder = _claim(world.mirror, BINDING)  # another worker's live run
    clock = Clock()
    worker = _worker(world, tmp_path, clock)
    assert worker.run_once("incremental") == "in_flight"
    state = sch.ScheduleStateFile(tmp_path / "state" / "schedule.json").load()
    assert state.retry_at == NOW + timedelta(minutes=15) and state.failures == 1
    assert _state(connect, holder) == ("fetching", None)  # never stolen early
    _age(connect, holder, 31)  # the holder stopped making progress
    clock.now = NOW + timedelta(minutes=45)
    assert worker.run_once("incremental") == "complete"
    assert _state(connect, holder) == ("failed", "abandoned")
    windows = _query(
        connect,
        "SELECT window_start, window_end FROM source_fetch_coverage c "
        "JOIN source_sync_runs r ON r.id = c.sync_run_id "
        "WHERE r.state = 'complete' AND c.resource = 'transactions' "
        "AND c.remote_account_id = %s",
        (A101,),
    )
    # Earlier tests in this module used the default 365-day window; the
    # worker's recovered run is the one 30-day window ending yesterday.
    yesterday = NOW.date() - timedelta(days=1)
    assert (yesterday - timedelta(days=sch.INCREMENTAL_DAYS - 1), yesterday) in {
        (start, end) for start, end in windows
    }
    state = sch.ScheduleStateFile(tmp_path / "state" / "schedule.json").load()
    assert state.failures == 0 and state.retry_at is None

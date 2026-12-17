"""FS-036 (#1577): scheduler, incremental windows, freshness, stuck runs, backoff.

Offline only (the autouse FS-006 harness blocks sockets and kills DB access).
A fake clock drives every schedule decision. The shadow sync is either the
real one over the in-memory mirror (window and watchdog wiring) or a
recording fake (worker scheduling). The live-MySQL stuck/lock paths are in
``tests/snaptrade_integration/test_scheduler_live.py``.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D101, D102, D103, D107, S101
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import freshness
from portfolio_utils.portfolio_db.connector_control import (
    Binding,
    ConnectorControl,
    ConsentRecord,
    InMemoryControlRepository,
)
from portfolio_utils.snaptrade import (
    envelope,
    schedule as sch,
    worker as w,
)
from portfolio_utils.snaptrade.sync import SyncReport

from .test_connector_worker import (
    BINDING,
    CONSENT,
    CRED_REF,
    OWNER,
    _env,
    _health,
    _write_secrets,
)
from .test_shadow_sync import (
    A101,
    NOW as SYNC_NOW,
    OWNER as SYNC_OWNER,
    World,
    _err,
)

# 12:00 UTC = 07:00 America/New_York (EST) on 2026-12-17.
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ALL = ("accounts", "balances", "positions", "transactions")


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


# -- freshness (shared constant) ------------------------------------------------------


def test_freshness_thresholds_are_36h_warn_and_72h_escalate():
    now = T0
    assert timedelta(hours=36) == freshness.WARN_AFTER
    assert timedelta(hours=72) == freshness.ESCALATE_AFTER
    assert freshness.classify(None, now) == "unknown"
    assert freshness.classify(now - timedelta(hours=35, minutes=59), now) == "fresh"
    assert freshness.classify(now - timedelta(hours=36), now) == "warn"
    assert freshness.classify(now - timedelta(hours=71, minutes=59), now) == "warn"
    assert freshness.classify(now - timedelta(hours=72), now) == "escalate"
    assert freshness.classify(now + timedelta(minutes=5), now) == "unknown"


def test_every_freshness_consumer_uses_the_shared_constant():
    from portfolio_utils.portfolio_db.read_api import service  # noqa: PLC0415

    assert service.DEFAULT_STALE_AFTER == freshness.WARN_AFTER
    assert freshness.WARN_AFTER.total_seconds() == envelope.DEFAULT_MAX_AGE_SECONDS


# -- pure planning ------------------------------------------------------------------


def test_first_run_is_a_full_reconcile():
    assert sch.plan_kind(sch.ScheduleState(), T0) == "full"


def test_daily_weekly_monthly_cadence():
    done = sch.ScheduleState(
        last_full_at=T0, last_reconcile_at=T0, last_incremental_at=T0
    )
    assert sch.plan_kind(done, T0 + timedelta(days=1)) == "incremental"
    assert sch.plan_kind(done, T0 + timedelta(days=6, hours=23)) == "incremental"
    assert sch.plan_kind(done, T0 + timedelta(days=7)) == "reconcile_90"
    assert sch.plan_kind(done, T0 + timedelta(days=30)) == "full"


def test_an_interrupted_full_reconcile_resumes_first():
    state = sch.ScheduleState(
        last_full_at=T0, last_reconcile_at=T0, full_cursor=date(2024, 1, 1)
    )
    assert sch.plan_kind(state, T0 + timedelta(days=1)) == "full"


def test_on_demand_kind_wins_and_unknown_is_refused():
    assert sch.plan_kind(sch.ScheduleState(), T0, "incremental") == "incremental"
    with pytest.raises(ValueError):
        sch.plan_kind(sch.ScheduleState(), T0, "weekly")


def test_windows_end_yesterday_and_overlap():
    today = T0.date()
    (inc,) = sch.plan_windows("incremental", today)
    assert inc.end == today - timedelta(days=1)
    assert (inc.end - inc.start).days + 1 == 30
    (rec,) = sch.plan_windows("reconcile_90", today)
    assert rec.end == inc.end and (rec.end - rec.start).days + 1 == 90
    # Tomorrow's 30-day window overlaps today's by 29 days.
    (nxt,) = sch.plan_windows("incremental", today + timedelta(days=1))
    assert (inc.end - nxt.start).days + 1 == 29


def test_full_reconcile_is_chunked_newest_first_without_gaps():
    today = T0.date()
    chunks = sch.plan_windows("full", today)
    assert len(chunks) == sch.FULL_HISTORY_DAYS // sch.FULL_CHUNK_DAYS
    assert chunks[0].end == today - timedelta(days=1)
    for newer, older in zip(chunks, chunks[1:]):
        assert older.end == newer.start - timedelta(days=1)
    covered = sum((c.end - c.start).days + 1 for c in chunks)
    assert covered == sch.FULL_HISTORY_DAYS
    assert all((c.end - c.start).days + 1 <= sch.FULL_CHUNK_DAYS for c in chunks)


def test_full_reconcile_resumes_from_the_cursor():
    today = T0.date()
    chunks = sch.plan_windows("full", today)
    resumed = sch.plan_windows("full", today, cursor=chunks[3].end)
    assert resumed == chunks[3:]


def test_a_cursor_older_than_history_restarts_the_reconcile():
    today = T0.date()
    stale = today - timedelta(days=sch.FULL_HISTORY_DAYS + 10)
    assert sch.plan_windows("full", today, cursor=stale) == sch.plan_windows(
        "full", today
    )


@pytest.mark.parametrize(
    "text",
    [
        "[" * 100000 + "]" * 100000,
        '{"last_status_at": "9999-12-31T23:59:59+00:00"}',
        '{"full_cursor": "0001-01-01"}',
        '{"retry_at": "2026-12-17T12:00:00"}',
    ],
)
def test_tampered_state_starts_fresh_instead_of_crashing(tmp_path, text):
    f = sch.ScheduleStateFile(tmp_path / "schedule.json")
    f.path.write_text(text, encoding="utf-8")
    assert f.load() == sch.ScheduleState()


def test_backoff_doubles_with_jitter_and_caps_at_six_hours():
    def top():
        return 1.0

    assert sch.backoff(0, top) == timedelta(0)
    assert sch.backoff(1, top) == timedelta(minutes=15)
    assert sch.backoff(2, top) == timedelta(minutes=30)
    assert sch.backoff(3, top) == timedelta(hours=1)
    assert sch.backoff(10, top) == timedelta(hours=6)
    assert sch.backoff(1, lambda: 0.0) == timedelta(minutes=7, seconds=30)


def test_watchdog_flags_30_minutes_without_progress():
    clock = Clock()
    beats = []
    dog = sch.Watchdog(clock, on_progress=lambda: beats.append(1))
    clock.advance(minutes=29)
    assert dog.stop_reason() is None
    dog.progress()
    clock.advance(minutes=29, seconds=59)
    assert dog.stop_reason() is None
    clock.advance(seconds=1)
    assert dog.stop_reason() == "stuck"
    assert beats == [1]


def test_schedule_state_round_trips_and_garbage_starts_fresh(tmp_path):
    f = sch.ScheduleStateFile(tmp_path / "s" / "schedule.json")
    assert f.load() == sch.ScheduleState()
    state = sch.ScheduleState(
        last_full_at=T0, full_cursor=date(2025, 1, 31), failures=2, retry_at=T0
    )
    f.save(state)
    assert f.load() == state
    f.path.write_text('{"failures": "x"}', encoding="utf-8")
    assert f.load() == sch.ScheduleState()
    f.path.write_text('{"balance": 1}', encoding="utf-8")
    assert f.load() == sch.ScheduleState()


# -- the real shadow sync: window and watchdog wiring ---------------------------------


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_sync_reads_the_given_window_and_watermarks_only_the_trailing_edge(world):
    yesterday = SYNC_NOW.date() - timedelta(days=1)
    start = yesterday - timedelta(days=29)
    # Discovery included: the watermark needs the provider's initial-sync flag.
    report = world.sync.run(world.job(), window=(start, yesterday))
    assert report.outcome == "complete"
    (row,) = world.coverage("transactions", A101)
    assert str(row["window_start"]) == start.isoformat()
    assert str(row["window_end"]) == yesterday.isoformat()
    assert str(row["complete_through"]) == yesterday.isoformat()


def test_an_older_full_chunk_never_moves_the_watermark(world):
    end = SYNC_NOW.date() - timedelta(days=400)
    start = end - timedelta(days=364)
    report = world.sync.run(world.job(), window=(start, end))
    assert report.outcome == "complete"
    (row,) = world.coverage("transactions", A101)
    assert str(row["window_end"]) == end.isoformat()
    assert row["complete_through"] is None


def test_sync_refuses_an_inverted_window(world):
    day = SYNC_NOW.date() - timedelta(days=2)
    with pytest.raises(ValueError):
        world.sync.run(world.job(), window=(day, day - timedelta(days=1)))


class StuckAfter:
    """Watchdog fake: reports progress calls; says stuck after ``n`` checks."""

    def __init__(self, n: int) -> None:
        self.n, self.checks, self.beats = n, 0, 0

    def stop_reason(self):
        self.checks += 1
        return "stuck" if self.checks > self.n else None

    def progress(self):
        self.beats += 1


def test_no_progress_stop_keeps_completed_batches_and_closes_the_run(world):
    dog = StuckAfter(3)
    report = world.sync.run(world.job(), watchdog=dog)
    assert (report.outcome, report.reason) == ("failed", "stuck")
    assert dog.beats == 3  # progress after every successful heartbeat
    row = world.run_row(report.run_id)
    assert (row["state"], row["error_class"]) == ("failed", "stuck")
    committed = [
        b
        for b in world.db.rows("source_snapshot_batches")
        if b["committed_at"] is not None
    ]
    assert committed  # completed staged work is kept, never rolled back
    open_batches = [
        b for b in world.db.rows("source_snapshot_batches") if b["committed_at"] is None
    ]
    assert open_batches == []


# -- worker scheduling ------------------------------------------------------------------


def _control(state: str = "ready", resources=ALL) -> ConnectorControl:
    repo = InMemoryControlRepository()
    # the worker runs only for its configured credential reference (#1579)
    repo.add_binding(Binding(BINDING, OWNER, "snaptrade", state), CRED_REF)
    repo.record_consent(
        ConsentRecord(
            id=CONSENT,
            owner_id=OWNER,
            provider="snaptrade",
            policy_version="v1",
            approved_resources=tuple(resources),
            approved_at=T0 - timedelta(days=1),
        )
    )
    return ConnectorControl(repo, w.ScheduleQueue(), clock=lambda: T0)


class RecordingSync:
    """Fake sync: records (resources, window); outcome per call from a script."""

    def __init__(self, outcomes=None) -> None:
        self.calls: list[tuple[tuple[str, ...], tuple[date, date] | None]] = []
        self.outcomes = list(outcomes or [])
        self.watchdogs = []

    def __call__(self, job, *, window=None, watchdog=None):
        self.calls.append((job.resources, window))
        self.watchdogs.append(watchdog)
        outcome = self.outcomes.pop(0) if self.outcomes else "complete"
        reason = None if outcome == "complete" else outcome
        return SyncReport(job.job_id, "run", outcome, reason, {"pages": 1})


def _worker(tmp_path, clock, sync, control=None, **env):
    cfg = w.WorkerConfig.from_env(_env(tmp_path, **env))
    return w.ConnectorWorker(
        cfg,
        control=control or _control(),
        sync=sync,
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(cfg.state_dir / "schedule.json"),
        rng=lambda: 1.0,
    )


def _state(tmp_path) -> sch.ScheduleState:
    return sch.ScheduleStateFile(tmp_path / "state" / "schedule.json").load()


def _trailing(days: int, today: date = T0.date()) -> tuple[date, date]:
    end = today - timedelta(days=1)
    return end - timedelta(days=days - 1), end


def test_first_run_reads_recent_data_then_full_history_in_chunks(tmp_path):
    clock, sync = Clock(), RecordingSync()
    assert _worker(tmp_path, clock, sync).run_once() == "complete"
    chunks = sch.plan_windows("full", T0.date())
    assert sync.calls[0] == (ALL, _trailing(30))  # recent data first
    assert [c[1] for c in sync.calls[1:]] == [(c.start, c.end) for c in chunks]
    assert {c[0] for c in sync.calls[1:]} == {("transactions",)}
    state = _state(tmp_path)
    assert state.full_cursor is None and state.last_full_at == T0
    assert state.last_reconcile_at == T0 and state.last_success_at == T0
    assert state.last_full_attempt_at == T0 and state.gaps == ()
    health = _health(tmp_path)
    assert health["window"] == "full" and health["freshness"] == "fresh"
    assert health["counters"]["pages"] == len(chunks) + 1
    assert health["known_gaps"] == 0 and health["state_persisted"] is True


def test_then_daily_30_weekly_90_monthly_full(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    worker.run_once()
    sync.calls.clear()
    clock.advance(days=1)
    worker.run_once()
    ((resources, (start, end)),) = sync.calls
    assert resources == ALL and (end - start).days + 1 == 30
    sync.calls.clear()
    clock.advance(days=6)
    worker.run_once()
    ((_, (start, end)),) = sync.calls
    assert (end - start).days + 1 == 90
    sync.calls.clear()
    clock.advance(days=23)
    worker.run_once()
    assert len(sync.calls) == 1 + len(sch.plan_windows("full", clock.now.date()))


def test_a_failed_chunk_saves_the_cursor_backs_off_and_resumes(tmp_path):
    clock = Clock()
    sync = RecordingSync(["complete"] * 4 + ["failed"])
    worker = _worker(tmp_path, clock, sync)
    assert worker.run_once() == "failed"
    chunks = sch.plan_windows("full", T0.date())
    state = _state(tmp_path)
    assert state.full_cursor == chunks[3].end
    assert state.failures == 1 and state.retry_at == T0 + timedelta(minutes=15)
    assert state.last_full_at is None
    assert state.last_success_at == T0  # the recent window did complete
    sync.calls.clear()
    clock.advance(minutes=15)
    assert worker.run_once() == "complete"
    assert sync.calls[0] == (ALL, _trailing(30))
    assert sync.calls[1] == (("transactions",), (chunks[3].start, chunks[3].end))
    assert len(sync.calls) == 1 + len(chunks) - 3
    state = _state(tmp_path)
    assert state.full_cursor is None and state.failures == 0
    assert state.retry_at is None


def test_full_on_demand(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    worker.run_once()
    sync.calls.clear()
    clock.advance(hours=2)
    worker.run_once("full")
    assert len(sync.calls) == 1 + len(sch.plan_windows("full", clock.now.date()))


def test_a_persistently_incomplete_chunk_never_starves_recent_data(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())

    class OldChunkIncomplete(RecordingSync):
        def __call__(self, job, *, window=None, watchdog=None):
            self.outcomes = [
                (
                    "incomplete"
                    if window == (chunks[2].start, chunks[2].end)
                    else "complete"
                )
            ]
            return super().__call__(job, window=window, watchdog=watchdog)

    sync = OldChunkIncomplete()
    worker = _worker(tmp_path, clock, sync)
    for attempt in (1, 2):
        sync.calls.clear()
        assert worker.run_once() == "incomplete"
        assert sync.calls[0] == (ALL, _trailing(30, clock.now.date()))
        state = _state(tmp_path)
        assert state.chunk_attempts == attempt and state.gaps == ()
        assert state.full_cursor == chunks[2].end
        assert state.last_success_at == clock.now  # recent data stays fresh
        clock.advance(hours=1)
    sync.calls.clear()
    assert worker.run_once() == "complete"  # third strike: a known gap
    assert sync.calls[0][1] == _trailing(30, clock.now.date())
    state = _state(tmp_path)
    assert state.gaps == ((chunks[2].start, chunks[2].end),)
    assert state.full_cursor is None and state.chunk_attempts == 0
    assert state.last_full_at == clock.now
    health = _health(tmp_path)
    assert health["known_gaps"] == 1 and health["freshness"] == "fresh"
    # Later daily runs are plain 30-day windows again.
    sync.calls.clear()
    clock.advance(days=1)
    worker.run_once()
    assert sync.calls == [(ALL, _trailing(30, clock.now.date()))]


def test_state_write_failure_keeps_backoff_in_memory_and_is_unhealthy(tmp_path):
    clock = Clock()
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    sync = RecordingSync(["failed"] * 3)
    worker = w.ConnectorWorker(
        cfg,
        control=_control(),
        sync=sync,
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(blocker / "schedule.json"),
        rng=lambda: 1.0,
    )
    for expected in (15, 30, 60):
        worker.run_once()
        assert worker._next_due(clock.now) == (
            clock.now + timedelta(minutes=expected),
            "data",
        )
        clock.advance(minutes=expected)
    assert worker.state_persisted is False
    health = _health(tmp_path)
    assert health["state_persisted"] is False
    # #1620: the real reason is kept; the persistence problem is reported beside it.
    assert health["reason"] == "failed"
    assert health["state_issue"] == "state_not_persisted"
    assert not w.HealthFile.check(cfg.state_dir / "health.json", clock.now)
    assert worker.run_once() == "complete"  # a full reconcile, kept in memory
    # Still unhealthy after a successful run: the state cannot be persisted.
    assert _health(tmp_path)["last_outcome"] == "complete"
    assert not w.HealthFile.check(cfg.state_dir / "health.json", clock.now)
    sync.calls.clear()
    clock.advance(hours=1)
    worker.run_once()
    assert len(sync.calls) == 1  # not another full-history pass


def test_once_never_touches_the_daemon_state_while_it_runs(tmp_path):
    clock = Clock()
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    holder = w.SingleFlight(cfg.state_dir / "worker.lock")
    assert holder.acquire()
    try:
        once = w.ConnectorWorker(
            cfg,
            control=_control(),
            sync=RecordingSync(),
            health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
            lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
            clock=clock,
            daemon=False,
        )
        assert once.run_once() == "in_flight"
    finally:
        holder.release()
    assert not (cfg.state_dir / "schedule.json").exists()
    assert not (cfg.state_dir / "health.json").exists()


def test_future_dates_in_state_are_ignored_and_logged(tmp_path, caplog):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    future = T0 + timedelta(days=400)
    sch.ScheduleStateFile(worker._schedule.path).save(
        sch.ScheduleState(
            last_full_at=future,
            last_reconcile_at=future,
            last_status_at=future,
            retry_at=T0 + timedelta(days=30),
        )
    )
    caplog.set_level("WARNING")
    assert worker._next_due(clock.now)[1] == "status"
    assert worker._next_due(clock.now)[0] == clock.now + timedelta(hours=6)
    assert "future date" in caplog.text
    worker.run_once()
    assert len(sync.calls) == 1 + len(sch.plan_windows("full", T0.date()))


def test_repeated_failures_back_off_exponentially_and_reset_on_success(tmp_path):
    clock = Clock()
    sync = RecordingSync(["failed"] * 4)
    worker = _worker(tmp_path, clock, sync)
    for expected in (15, 30, 60, 120):
        worker.run_once()
        assert _state(tmp_path).retry_at == clock.now + timedelta(minutes=expected)
        clock.advance(minutes=expected)
    assert _state(tmp_path).failures == 4
    worker.run_once()
    assert _state(tmp_path).failures == 0 and _state(tmp_path).retry_at is None


@pytest.mark.parametrize("stop", ["blocked", "paused", "cancelled"])
def test_kill_switch_stops_never_retry(tmp_path, stop):
    clock = Clock()
    worker = _worker(tmp_path, clock, RecordingSync([stop]))
    assert worker.run_once() == stop
    state = _state(tmp_path)
    assert state.retry_at is None and state.failures == 0
    assert state.last_success_at is None


@pytest.mark.parametrize("binding_state", ["paused", "disconnected"])
def test_kill_switch_stops_every_job_kind_before_any_fetch(tmp_path, binding_state):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync, control=_control(binding_state))
    for kind in ("auto", "full", "incremental", "reconcile_90"):
        assert worker.run_once(kind) == "blocked"
    assert worker.poll_status() == "blocked"
    assert sync.calls == []
    assert _state(tmp_path).retry_at is None


def test_in_flight_retries_and_is_flagged_stuck_after_30_minutes(tmp_path):
    clock = Clock()
    sync = RecordingSync(["in_flight"] * 3)
    worker = _worker(tmp_path, clock, sync)
    assert worker.run_once() == "in_flight"
    assert _state(tmp_path).in_flight_since == T0
    assert _state(tmp_path).retry_at == T0 + timedelta(minutes=15)
    clock.advance(minutes=15)
    assert worker.run_once() == "in_flight"
    assert _health(tmp_path)["reason"] == "in_flight"
    clock.advance(minutes=30)
    assert worker.run_once() == "stuck"
    health = _health(tmp_path)
    assert (health["last_outcome"], health["reason"]) == ("stuck", "stuck_run")
    assert not w.HealthFile.check(tmp_path / "state" / "health.json", clock.now)
    # The next claim recovers (mirror takeover); the flag clears.
    clock.advance(hours=1)
    assert worker.run_once() == "complete"
    assert _state(tmp_path).in_flight_since is None


def test_watchdog_progress_refreshes_the_health_heartbeat(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    worker.run_once("incremental")
    (dog,) = sync.watchdogs
    assert isinstance(dog, sch.Watchdog)
    clock.advance(minutes=40)
    dog.progress()
    updated = datetime.fromisoformat(_health(tmp_path)["updated_at"])
    assert updated == clock.now


def test_status_poll_reads_connection_metadata_only(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    assert worker.poll_status() == "complete"
    assert sync.calls == [(("accounts",), None)]
    state = _state(tmp_path)
    assert state.last_status_at == T0 and state.last_success_at is None
    assert _health(tmp_path)["last_status_at"] == T0.isoformat()


def test_status_poll_is_skipped_without_discovery(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(
        tmp_path, clock, sync, SNAPTRADE_WORKER_RESOURCES="positions,transactions"
    )
    assert worker.poll_status() == "skipped"
    assert sync.calls == []


def test_next_due_picks_the_earliest_of_daily_retry_and_status_poll(tmp_path):
    clock, sync = Clock(T0 + timedelta(hours=1)), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    daily = w.next_run_at(clock.now, worker._config.daily_at, "America/New_York")
    due, kind = worker._next_due(clock.now)
    assert (due, kind) == (clock.now + timedelta(hours=6), "status")
    sch.ScheduleStateFile(worker._schedule.path).save(
        sch.ScheduleState(retry_at=clock.now + timedelta(minutes=5))
    )
    assert worker._next_due(clock.now) == (clock.now + timedelta(minutes=5), "data")
    off = _worker(tmp_path / "b", clock, sync, SNAPTRADE_WORKER_STATUS_POLL_HOURS="0")
    assert off._next_due(clock.now) == (daily, "data")


def test_status_poll_interval_is_at_most_six_hours(tmp_path):
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    assert cfg.status_poll_hours == 6
    for bad in ("7", "-1", "x"):
        with pytest.raises(w.WorkerRefused):
            w.WorkerConfig.from_env(
                _env(tmp_path, SNAPTRADE_WORKER_STATUS_POLL_HOURS=bad)
            )


def test_health_freshness_warns_at_36h_and_escalates_at_72h(tmp_path):
    clock, sync = Clock(), RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    worker.run_once()
    sync.outcomes = ["failed"] * 50
    clock.advance(hours=36)
    worker.run_once()
    assert _health(tmp_path)["freshness"] == "warn"
    clock.advance(hours=36)
    worker.run_once()
    health = _health(tmp_path)
    assert health["freshness"] == "escalate"
    assert health["last_success_at"] == T0.isoformat()


def test_serve_runs_status_polls_and_daily_runs_on_a_fake_clock(tmp_path):
    clock = Clock(T0 + timedelta(minutes=1))
    sync = RecordingSync()
    worker = _worker(tmp_path, clock, sync)
    stop = w.threading.Event()

    def fake_wait(seconds):
        clock.advance(seconds=seconds)
        if clock.now >= T0 + timedelta(days=1, seconds=30):
            stop.set()
        return stop.is_set()

    worker.serve(stop, wait=fake_wait)
    kinds = [c[0] for c in sync.calls]
    assert kinds.count(("accounts",)) == 3  # +6h, +12h, +18h
    assert ALL in kinds  # the 07:00 daily run (first: full reconcile)
    assert _health(tmp_path)["state"] == "stopped"


def test_health_and_state_files_hold_no_secret_or_financial_value(tmp_path):
    clock, sync = Clock(), RecordingSync(["failed"])
    _worker(tmp_path, clock, sync).run_once()
    text = (tmp_path / "state" / "schedule.json").read_text("utf-8")
    assert set(json.loads(text)) <= set(sch.ScheduleState.__dataclass_fields__)
    assert OWNER not in text and BINDING not in text
    assert set(_health(tmp_path)) <= w.HEALTH_FIELDS


def test_build_service_uses_the_shared_stuck_timeout_for_takeover(tmp_path):
    _write_secrets(tmp_path)
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    service = w.build_service(cfg, w.load_secrets(cfg), connect=lambda db: None)
    shadow = service.sync.__self__
    assert shadow._config.stale_after_seconds == int(sch.STUCK_AFTER.total_seconds())


def test_main_once_accepts_a_window_kind(tmp_path, monkeypatch):
    seen = []

    class Fake:
        def __init__(self, *a, **k):
            pass

        state_persisted = True

        def run_once(self, window="auto"):
            seen.append(window)
            return "complete"

    _write_secrets(tmp_path)
    monkeypatch.setattr(w, "ConnectorWorker", Fake)
    monkeypatch.setattr(
        w, "build_service", lambda c, s: w.ConnectorService(None, None, None, None)
    )
    assert w.main(["once", "--window", "full"], env=_env(tmp_path)) == w.EXIT_OK
    assert seen == ["full"]
    with pytest.raises(SystemExit):
        w.main(["once", "--window", "weekly"], env=_env(tmp_path))


def test_a_known_gap_on_the_real_sync_never_moves_the_watermark(world, tmp_path):
    """Worker + real shadow sync: the newest chunk (ending yesterday) fails."""
    gap = sch.plan_windows("full", SYNC_NOW.date())[0]
    world.transport.hooks["/transactions"] = lambda q: (
        _err(500) if q.get("startDate") == gap.start.isoformat() else None
    )
    clock = Clock(SYNC_NOW)
    cfg = w.WorkerConfig(
        enabled=True,
        owner_id=SYNC_OWNER,
        resources=ALL,
        state_dir=tmp_path / "st",
        credential_ref=CRED_REF,  # matches the shadow-sync binding (#1579)
        erasure_ledger=os.environ["PDP_ERASURE_LEDGER"],  # empty ledger (FS-039)
    )
    worker = w.ConnectorWorker(
        cfg,
        control=world.control,
        sync=world.sync.run,
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        rng=lambda: 1.0,
    )
    for _ in range(sch.GAP_AFTER_ATTEMPTS):
        worker.run_once()
        clock.advance(hours=1)
    state = sch.ScheduleStateFile(cfg.state_dir / "schedule.json").load()
    assert state.gaps == ((gap.start, gap.end),)
    gap_rows = [
        r
        for r in world.coverage("transactions")
        if str(r["window_start"]) == gap.start.isoformat()
    ]
    assert len(gap_rows) == 2 * sch.GAP_AFTER_ATTEMPTS  # two accounts, 3 tries
    assert all(r["state"] in ("incomplete", "error") for r in gap_rows)
    assert all(r["complete_through"] is None for r in gap_rows)
    health = json.loads((cfg.state_dir / "health.json").read_text("utf-8"))
    assert health["known_gaps"] == 1


# -- #1620: gap clearing, failed-chunk cap, weekly 90 while full pending, once vs daemon


def _seed(tmp_path, clock, **fields):
    path = tmp_path / "state" / "schedule.json"
    sch.ScheduleStateFile(path).save(sch.ScheduleState(**fields))


def _due_full(**extra):
    """Return a state whose monthly full reconcile is due; recent syncs are current."""
    return {
        "last_full_at": T0 - timedelta(days=31),
        "last_reconcile_at": T0 - timedelta(days=1),
        "last_incremental_at": T0 - timedelta(days=1),
        "last_success_at": T0 - timedelta(days=1),
        **extra,
    }


def test_a_later_full_run_that_refetches_a_gap_clears_it(tmp_path):
    clock, sync = Clock(), RecordingSync()
    chunks = sch.plan_windows("full", T0.date())
    # One gap is exactly a chunk; the other straddles two chunks.
    straddle = (
        chunks[4].start + timedelta(days=100),
        chunks[3].end - timedelta(days=100),
    )
    _seed(
        tmp_path,
        clock,
        **_due_full(gaps=((chunks[2].start, chunks[2].end), straddle)),
    )
    assert _worker(tmp_path, clock, sync).run_once() == "complete"
    state = _state(tmp_path)
    assert state.gaps == () and state.full_cursor is None
    assert _health(tmp_path)["known_gaps"] == 0


def test_a_gap_stays_while_its_range_is_still_not_refetched(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())
    gap = (chunks[2].start, chunks[2].end)
    _seed(tmp_path, clock, **_due_full(gaps=(gap,)))
    sync = RecordingSync(["complete"] * 3 + ["incomplete"])  # chunk 2 fails again
    assert _worker(tmp_path, clock, sync).run_once() == "incomplete"
    assert _state(tmp_path).gaps == (gap,)


def test_a_chunk_that_fails_outright_becomes_a_gap_after_the_same_cap(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())

    class OldChunkFails(RecordingSync):
        def __call__(self, job, *, window=None, watchdog=None):
            bad = window == (chunks[2].start, chunks[2].end)
            self.outcomes = ["failed" if bad else "complete"]
            return super().__call__(job, window=window, watchdog=watchdog)

    worker = _worker(tmp_path, clock, OldChunkFails())
    for attempt in (1, 2):
        assert worker.run_once() == "failed"
        state = _state(tmp_path)
        assert state.chunk_attempts == attempt and state.gaps == ()
        assert state.full_cursor == chunks[2].end
        clock.advance(hours=1)
    assert worker.run_once() == "complete"  # third strike: a known gap, no more retries
    state = _state(tmp_path)
    assert state.gaps == ((chunks[2].start, chunks[2].end),)
    assert state.full_cursor is None and state.chunk_attempts == 0


def test_the_weekly_90_day_run_is_not_skipped_while_a_full_run_is_pending(tmp_path):
    clock, sync = Clock(), RecordingSync()
    chunks = sch.plan_windows("full", T0.date())
    _seed(
        tmp_path,
        clock,
        full_cursor=chunks[3].end,
        last_reconcile_at=T0 - timedelta(days=8),
        last_success_at=T0 - timedelta(days=1),
    )
    assert _worker(tmp_path, clock, sync).run_once() == "complete"
    assert sync.calls[0] == (ALL, _trailing(90))  # the weekly window still runs
    assert sync.calls[1][1] == (chunks[3].start, chunks[3].end)  # then the resume
    assert _state(tmp_path).last_reconcile_at == T0


def test_a_recent_reconcile_keeps_the_30_day_window_while_full_is_pending(tmp_path):
    clock, sync = Clock(), RecordingSync()
    chunks = sch.plan_windows("full", T0.date())
    _seed(
        tmp_path,
        clock,
        full_cursor=chunks[3].end,
        last_reconcile_at=T0 - timedelta(days=2),
    )
    _worker(tmp_path, clock, sync).run_once()
    assert sync.calls[0] == (ALL, _trailing(30))


def test_the_daemon_takes_the_cursor_and_gaps_a_newer_once_run_saved(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())
    daemon = _worker(tmp_path, clock, RecordingSync(["complete"] * 4 + ["failed"]))
    assert daemon.run_once() == "failed"  # the daemon remembers a pending cursor
    assert _state(tmp_path).full_cursor == chunks[3].end
    clock.advance(hours=1)
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    once = w.ConnectorWorker(
        cfg,
        control=_control(),
        sync=RecordingSync(),
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(cfg.state_dir / "schedule.json"),
        daemon=False,
    )
    assert once.run_once("full") == "complete"  # finished the history, cursor cleared
    assert _state(tmp_path).full_cursor is None
    assert _state(tmp_path).gaps == () and _state(tmp_path).chunk_attempts == 0
    daemon._sync.calls.clear()
    clock.advance(hours=1)
    assert daemon.run_once() == "complete"
    # No re-fetch of the history the once run already completed.
    assert daemon._sync.calls == [(ALL, _trailing(30, clock.now.date()))]
    final = _state(tmp_path)
    assert final.full_cursor is None and final.chunk_attempts == 0
    assert final.gaps == ()


def test_the_daemons_own_newer_cursor_still_beats_an_older_file(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    sync = RecordingSync(["complete"] * 4 + ["failed", "complete"])
    worker = w.ConnectorWorker(
        cfg,
        control=_control(),
        sync=sync,
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(blocker / "schedule.json"),  # cannot persist
        rng=lambda: 1.0,
    )
    assert worker.run_once() == "failed"
    clock.advance(hours=1)
    sync.calls.clear()
    worker.run_once()
    assert sync.calls[1][1] == (chunks[3].start, chunks[3].end)  # resumes from memory


def test_state_not_persisted_is_reported_beside_the_real_reason(tmp_path):
    clock = Clock()
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    worker = w.ConnectorWorker(
        cfg,
        control=_control(),
        sync=RecordingSync(["failed"]),
        health=w.HealthFile(cfg.state_dir / "health.json", clock=clock),
        lock=w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=clock,
        schedule=sch.ScheduleStateFile(blocker / "schedule.json"),
        rng=lambda: 1.0,
    )
    worker.run_once()
    health = _health(tmp_path)
    assert health["reason"] == "failed"
    assert health["state_issue"] == "state_not_persisted"
    assert health["state_persisted"] is False


D = date(2026, 6, 10)


def _d(n):
    return D + timedelta(days=n)


@pytest.mark.parametrize(
    ("gaps", "cut", "expected"),
    [
        ([(_d(0), _d(9))], (_d(0), _d(4)), [(_d(5), _d(9))]),  # shrinks from the left
        ([(_d(0), _d(9))], (_d(5), _d(12)), [(_d(0), _d(4))]),  # shrinks from the right
        ([(_d(0), _d(9))], (_d(3), _d(6)), [(_d(0), _d(2)), (_d(7), _d(9))]),  # split
        ([(_d(0), _d(9))], (_d(10), _d(20)), [(_d(0), _d(9))]),  # adjacent: untouched
        ([(_d(5), _d(9))], (_d(0), _d(4)), [(_d(5), _d(9))]),  # adjacent below
        ([(_d(0), _d(9))], (_d(30), _d(40)), [(_d(0), _d(9))]),  # no overlap
        ([(_d(2), _d(4))], (_d(0), _d(9)), []),  # fully covered
        ([(_d(0), _d(9))], (_d(0), _d(9)), []),  # exact
    ],
)
def test_subtract_range(gaps, cut, expected):
    assert sch.subtract_range(tuple(gaps), *cut) == tuple(expected)


def test_add_gap_dedupes_normalizes_and_caps():
    gaps = sch.add_gap((), _d(5), _d(9))
    assert sch.add_gap(gaps, _d(5), _d(9)) == gaps  # duplicate
    assert sch.add_gap(gaps, _d(7), _d(12)) == ((_d(5), _d(12)),)  # overlap merges
    assert sch.add_gap(gaps, _d(10), _d(12)) == ((_d(5), _d(12)),)  # adjacent merges
    assert sch.add_gap(gaps, _d(0), _d(2)) == ((_d(0), _d(2)), (_d(5), _d(9)))  # sorted
    assert sch.add_gap((), _d(9), _d(5)) == ((_d(5), _d(9)),)  # inverted is swapped
    many = ()
    for i in range(sch.MAX_GAPS + 5):
        many = sch.add_gap(many, _d(i * 10), _d(i * 10 + 1))
    assert len(many) == sch.MAX_GAPS and many[-1] == (
        _d((sch.MAX_GAPS + 4) * 10),
        _d((sch.MAX_GAPS + 4) * 10 + 1),
    )


def test_newer_full_progress_unions_gaps_and_ignores_older_files():
    mem = sch.ScheduleState(
        last_full_attempt_at=T0, gaps=((_d(0), _d(1)),), chunk_attempts=2
    )
    newer = sch.ScheduleState(
        last_full_attempt_at=T0 + timedelta(hours=1),
        gaps=((_d(5), _d(6)),),
        full_cursor=_d(3),
    )
    merged = sch.newer_full_progress(mem, newer)
    assert merged.gaps == ((_d(0), _d(1)), (_d(5), _d(6)))  # memory-only gap kept
    assert merged.full_cursor == _d(3) and merged.chunk_attempts == 0
    older = newer.with_(last_full_attempt_at=T0 - timedelta(hours=1))
    assert sch.newer_full_progress(mem, older) == mem


def test_a_future_dated_file_cannot_win_the_progress_merge(tmp_path):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())
    sync = RecordingSync(["complete"] * 4 + ["failed"])
    worker = _worker(tmp_path, clock, sync)
    assert worker.run_once() == "failed"
    sch.ScheduleStateFile(worker._schedule.path).save(
        _state(tmp_path).with_(
            last_full_attempt_at=T0 + timedelta(days=400), full_cursor=None
        )
    )
    clock.advance(hours=1)
    sync.calls.clear()
    worker.run_once()
    assert sync.calls[1][1] == (chunks[3].start, chunks[3].end)  # memory cursor kept


@pytest.mark.parametrize(
    ("why", "counts"),
    [("rate_limited", False), ("timeout", False), ("internal_error", True)],
)
def test_rate_limit_and_timeout_failures_are_not_strikes(tmp_path, why, counts):
    clock = Clock()
    chunks = sch.plan_windows("full", T0.date())

    class Flaky(RecordingSync):
        def __call__(self, job, *, window=None, watchdog=None):
            self.calls.append((job.resources, window))
            if window == (chunks[2].start, chunks[2].end):
                return SyncReport(job.job_id, "run", "failed", why, {})
            return SyncReport(job.job_id, "run", "complete", None, {})

    worker = _worker(tmp_path, clock, Flaky())
    for _ in range(sch.GAP_AFTER_ATTEMPTS + 1):
        worker.run_once()
        clock.advance(hours=1)
    state = _state(tmp_path)
    assert (state.gaps != ()) is counts
    if not counts:
        assert state.chunk_attempts == 0 and state.full_cursor == chunks[2].end


def test_an_explicit_incremental_run_widens_to_90_days_when_reconcile_is_overdue(
    tmp_path,
):
    clock, sync = Clock(), RecordingSync()
    _seed(
        tmp_path,
        clock,
        last_full_at=T0 - timedelta(days=3),
        last_reconcile_at=T0 - timedelta(days=8),
        last_success_at=T0 - timedelta(days=1),
    )
    _worker(tmp_path, clock, sync).run_once("incremental")
    assert sync.calls == [(ALL, _trailing(90))]
    assert _state(tmp_path).last_reconcile_at == T0

"""FS-024 (#1565): mirror repository support for shadow sync.

Single-flight run claims, heartbeats, page observations with coverage clocks,
no-change receipts and run closing, offline against the SQLite fake.
"""

# pylint: disable=redefined-outer-name
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.snaptrade_cache.repository import (
    FetchCompleteness,
    IncompleteSyncRun,
    MirrorError,
    MirrorRepository,
    MirrorWriteError,
    Page,
    StoragePolicy,
    SyncRunInFlight,
)

from .isolation import load_fixture
from .mirror_fakedb import FakeMirrorDB

ACCOUNT = "00000000-0000-4000-8000-000000000104"
BINDING = "11111111-1111-4111-8111-111111111111"
POLICY = "22222222-2222-4222-8222-222222222222"
VERSIONS = {"schema_version": "snaptrade-openapi-test", "adapter_version": "t"}


class StaticKeys:
    """Random keys per test, never from the environment."""

    def __init__(self) -> None:
        self._enc, self._addr = os.urandom(32), os.urandom(32)

    def active_key_id(self) -> str:
        return "k1"

    def encryption_key(self, key_id: str) -> bytes:
        return self._enc

    def addressing_key(self) -> bytes:
        return self._addr


@pytest.fixture
def db(tmp_path: Path) -> FakeMirrorDB:
    return FakeMirrorDB(tmp_path / "mirror.sqlite")


@pytest.fixture
def repo(db: FakeMirrorDB) -> MirrorRepository:
    return MirrorRepository(db.connect, StaticKeys(), StoragePolicy(10**12))


def _claim(repo: MirrorRepository, **kw) -> str:
    return repo.claim_sync_run(
        binding_id=BINDING,
        consent_policy_id=POLICY,
        policy_epoch=3,
        requested_by="owner",
        scope={"resources": ["positions"]},
        **kw,
    )


def _txn_page(name: str) -> Page:
    return Page(
        body=load_fixture(f"transactions/{name}.json"),
        operation="get_transactions",
        request_params={"offset": 0, "limit": 4},
    )


# -- single flight ---------------------------------------------------------------


def test_claim_refuses_a_second_live_run_for_the_same_binding(repo, db):
    first = _claim(repo)
    with pytest.raises(SyncRunInFlight):
        _claim(repo)
    runs = db.rows("source_sync_runs")
    assert [r["id"] for r in runs] == [first]
    assert runs[0]["state"] == "fetching"


def test_claim_allows_other_bindings(repo):
    _claim(repo)
    other = repo.claim_sync_run(
        binding_id="33333333-3333-4333-8333-333333333333",
        consent_policy_id=POLICY,
        policy_epoch=1,
        requested_by="schedule",
        scope={},
    )
    assert other


def test_claim_after_close_is_allowed(repo):
    first = _claim(repo)
    repo.close_sync_run(first, state="paused", error_class="paused", counters={})
    assert _claim(repo) != first


def test_claim_takes_over_an_abandoned_run(repo, db):
    first = _claim(repo)
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
        "%Y-%m-%d %H:%M:%S.%f"
    )
    raw = __import__("sqlite3").connect(db.path)
    raw.execute(
        "UPDATE source_sync_runs SET heartbeat_at = ? WHERE id = ?", (old, first)
    )
    raw.commit()
    raw.close()
    second = _claim(repo, stale_after_seconds=600)
    states = {
        r["id"]: (r["state"], r["error_class"]) for r in db.rows("source_sync_runs")
    }
    assert states[first] == ("failed", "abandoned")
    assert states[second] == ("fetching", None)


def test_claim_uses_a_locking_read(repo, db):
    _claim(repo)
    sqls = [s for s, _ in db.statements if "source_sync_runs" in s and "SELECT" in s]
    assert any(s.rstrip().upper().endswith("FOR UPDATE") for s in sqls)


# -- heartbeat ---------------------------------------------------------------------


def test_heartbeat_refuses_a_run_that_is_no_longer_fetching(repo):
    run = _claim(repo)
    repo.heartbeat(run)
    repo.close_sync_run(run, state="cancelled", error_class="stale_epoch", counters={})
    with pytest.raises(MirrorError) as err:
        repo.heartbeat(run)
    assert err.value.error_class == "run_state"


def test_heartbeat_fails_when_mysql_is_unavailable(repo, db):
    run = _claim(repo)
    db.fail_on = "heartbeat_at"
    with pytest.raises(MirrorWriteError):
        repo.heartbeat(run)


# -- observations (transactions, discovery, no-change) -----------------------------


def test_complete_transaction_window_records_complete_through(repo, db):
    run = _claim(repo)
    pages = [_txn_page(f"transactions_page_{i}") for i in (1, 2, 3)]
    result = repo.record_observation(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="transactions",
        pages=pages,
        state="complete",
        window_start="2025-01-01",
        window_end="2025-12-31",
        complete_through="2025-12-31",
        initial_sync_state="done",
        schema_version="snaptrade-openapi-test",
    )
    assert result.page_count == 3
    (cov,) = db.rows("source_fetch_coverage")
    assert cov["state"] == "complete"
    assert cov["complete_through"] == "2025-12-31"
    assert cov["window_start"] == "2025-01-01"
    assert cov["window_end"] == "2025-12-31"
    assert cov["batch_id"] is None
    assert cov["page_count"] == 3
    obs = db.rows("source_payload_observations")
    assert len(obs) == 3 and all(o["batch_id"] is None for o in obs)
    assert len(db.rows("source_payloads")) == 3
    assert db.rows("source_snapshot_batches") == []


@pytest.mark.parametrize("state", ["incomplete", "error", "unverified"])
def test_watermark_never_advances_on_an_incomplete_observation(repo, state):
    run = _claim(repo)
    with pytest.raises(ValueError):
        repo.record_observation(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="transactions",
            pages=[_txn_page("transactions_page_1")],
            state=state,
            complete_through="2025-12-31",
            schema_version="s",
        )


def test_incomplete_observation_is_stored_as_evidence_without_watermark(repo, db):
    run = _claim(repo)
    repo.record_observation(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="transactions",
        pages=[_txn_page("transactions_page_1")],
        state="incomplete",
        error_class="missing_page",
        schema_version="s",
    )
    (cov,) = db.rows("source_fetch_coverage")
    assert (cov["state"], cov["complete_through"], cov["error_class"]) == (
        "incomplete",
        None,
        "missing_page",
    )


def test_coverage_only_error_needs_no_pages(repo, db):
    run = _claim(repo)
    repo.record_observation(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="positions_all",
        pages=[],
        state="error",
        error_class="fetch_failed",
        schema_version="s",
    )
    (cov,) = db.rows("source_fetch_coverage")
    assert (cov["state"], cov["page_count"]) == ("error", 0)


def test_observation_rejects_operation_not_allowed_for_resource(repo):
    run = _claim(repo)
    with pytest.raises(ValueError):
        repo.record_observation(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="transactions",
            pages=[Page(body={"results": []}, operation="get_positions")],
            state="complete",
            schema_version="s",
        )


def test_observation_rejects_unknown_state(repo):
    run = _claim(repo)
    with pytest.raises(ValueError):
        repo.record_observation(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="transactions",
            pages=[],
            state="not_fetched",
            schema_version="s",
        )


def test_observation_needs_a_fetching_run(repo):
    run = _claim(repo)
    repo.close_sync_run(run, state="paused", error_class="paused", counters={})
    with pytest.raises(MirrorError):
        repo.record_observation(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="transactions",
            pages=[],
            state="error",
            schema_version="s",
        )


def _positions_batch(repo, run, as_of="2025-12-01 00:00:00.000000"):
    return repo.write_batch(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="positions_all",
        pages=[
            Page(
                body=load_fixture("positions/positions_all.json"),
                operation="get_positions",
            )
        ],
        completeness=FetchCompleteness(complete=True, expected_pages=1),
        source_as_of=as_of,
        **VERSIONS,
    )


def test_latest_complete_batch_and_no_change_receipt(repo, db):
    run = _claim(repo)
    batch = _positions_batch(repo, run)
    assert repo.complete_sync_run(run) == "complete"
    latest = repo.latest_complete_batch(BINDING, ACCOUNT, "positions_all")
    assert latest is not None
    assert latest[0] == batch.batch_id
    assert latest[1] == datetime(2025, 12, 1, tzinfo=timezone.utc)

    run2 = _claim(repo)
    repo.record_observation(
        run2,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="positions_all",
        pages=[
            Page(
                body=load_fixture("positions/positions_all.json"),
                operation="get_positions",
            )
        ],
        state="complete",
        batch_id=batch.batch_id,
        schema_version="s",
    )
    assert repo.complete_sync_run(run2, counters={"no_change": 1}) == "complete"
    assert len(db.rows("source_snapshot_batches")) == 1  # no new generation
    cov = db.rows("source_fetch_coverage", "sync_run_id = ?", (run2,))
    assert cov[0]["batch_id"] == batch.batch_id
    # The identical page is reused, but the observation receipt is new.
    assert len(db.rows("source_payloads")) == 1
    assert len(db.rows("source_payload_observations")) == 2
    (row,) = db.rows("source_sync_runs", "id = ?", (run2,))
    assert row["counters"] == '{"no_change":1}'
    # The receipt never joins the prior batch's page set (rebuild unchanged).
    assert repo.rebuild(batch.batch_id).matches_stored


def test_no_change_must_point_at_a_complete_batch_of_the_same_scope(repo):
    run = _claim(repo)
    batch = _positions_batch(repo, run)
    with pytest.raises(MirrorError):
        repo.record_observation(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="balances_v2",
            pages=[],
            state="complete",
            batch_id=batch.batch_id,
            schema_version="s",
        )


def test_latest_complete_batch_ignores_incomplete(repo):
    run = _claim(repo)
    repo.write_batch(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="positions_all",
        pages=[
            Page(
                body=load_fixture("positions/positions_all.json"),
                operation="get_positions",
            )
        ],
        completeness=FetchCompleteness(complete=False, expected_pages=1),
        **VERSIONS,
    )
    assert repo.latest_complete_batch(BINDING, ACCOUNT, "positions_all") is None


# -- run completion ------------------------------------------------------------------


def test_run_with_only_complete_observations_completes(repo, db):
    run = _claim(repo)
    repo.record_observation(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="transactions",
        pages=[_txn_page("transactions_empty_initial_sync")],
        state="verified_empty",
        schema_version="s",
    )
    assert repo.complete_sync_run(run) == "complete"


def test_run_with_an_incomplete_observation_is_incomplete(repo, db):
    run = _claim(repo)
    _positions_batch(repo, run)
    repo.record_observation(
        run,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="transactions",
        pages=[_txn_page("transactions_page_1")],
        state="incomplete",
        schema_version="s",
    )
    with pytest.raises(IncompleteSyncRun):
        repo.complete_sync_run(run, counters={"resources_incomplete": 1})
    (row,) = db.rows("source_sync_runs", "id = ?", (run,))
    assert row["state"] == "incomplete"
    assert row["counters"] == '{"resources_incomplete":1}'


@pytest.mark.parametrize("state", ["complete", "fetching", "queued", "bogus"])
def test_close_refuses_non_terminal_or_complete_states(repo, state):
    run = _claim(repo)
    with pytest.raises(ValueError):
        repo.close_sync_run(run, state=state, error_class=None, counters={})


def test_close_rejects_non_count_counters(repo):
    run = _claim(repo)
    with pytest.raises(ValueError):
        repo.close_sync_run(
            run, state="failed", error_class="x", counters={"value": "12.5"}
        )


def test_complete_refuses_a_run_taken_over_as_abandoned(repo, db):
    run = _claim(repo)
    repo.close_sync_run(run, state="failed", error_class="abandoned", counters={})
    with pytest.raises(MirrorError) as err:
        repo.complete_sync_run(run)
    assert err.value.error_class == "run_state"
    (row,) = db.rows("source_sync_runs", "id = ?", (run,))
    assert (row["state"], row["error_class"]) == ("failed", "abandoned")


@pytest.mark.parametrize("errno", [1213, 1205])
def test_claim_that_loses_a_lock_race_is_in_flight(repo, db, errno):
    from .mirror_fakedb import FakeOperationalError

    db.fail_on = "INSERT INTO source_sync_runs"
    db.fail_exc = FakeOperationalError(errno, "lock conflict")
    with pytest.raises(SyncRunInFlight):
        _claim(repo)
    assert db.rows("source_sync_runs") == []
    assert db.rollbacks == 1


def test_claim_other_driver_errors_stay_write_errors(repo, db):
    from .mirror_fakedb import FakeOperationalError

    db.fail_on = "INSERT INTO source_sync_runs"
    db.fail_exc = FakeOperationalError(2006, "server has gone away")
    with pytest.raises(MirrorWriteError):
        _claim(repo)


def test_emitted_writer_grants_cover_exactly_what_sync_updates():
    from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm

    text = "\n".join(mm.grant_statements("tables"))
    runs = re.search(
        r"GRANT UPDATE \(([^)]*)\) ON \S+\.source_sync_runs TO 'pdp_sync_writer'",
        text,
    )
    assert runs is not None
    granted = {c.strip() for c in runs.group(1).split(",")}
    # Columns the FS-024 run lifecycle writes (claim takeover, heartbeat, close,
    # complete): all granted, and nothing that rewrites run identity or scope.
    assert {
        "state",
        "counters",
        "error_class",
        "heartbeat_at",
        "finished_at",
    } <= granted
    assert not granted & {
        "id",
        "binding_id",
        "consent_policy_id",
        "policy_epoch",
        "scope",
    }
    for table in (
        "source_sync_runs",
        "source_fetch_coverage",
        "source_payloads",
        "source_payload_observations",
        "source_snapshot_batches",
    ):
        assert (
            f"GRANT SELECT, INSERT ON {mm.TARGET_DATABASE}.{table} TO 'pdp_sync_writer';"
            in text
        )
    assert "DELETE" not in text


def test_write_batch_veto_rolls_back_everything(repo, db):
    from portfolio_utils.snaptrade_cache.repository import CommitVetoed

    run = _claim(repo)
    with pytest.raises(CommitVetoed) as err:
        repo.write_batch(
            run,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="positions_all",
            pages=[
                Page(
                    body=load_fixture("positions/positions_all.json"),
                    operation="get_positions",
                )
            ],
            completeness=FetchCompleteness(complete=True, expected_pages=1),
            before_commit=lambda: "stale_epoch",
            **VERSIONS,
        )
    assert err.value.reason == "stale_epoch"
    for table in (
        "source_snapshot_batches",
        "source_payloads",
        "source_payload_observations",
        "source_fetch_coverage",
        "source_position_snapshots",
    ):
        assert db.rows(table) == []


def test_observation_veto_rolls_back_and_none_commits(repo, db):
    from portfolio_utils.snaptrade_cache.repository import CommitVetoed

    run = _claim(repo)
    kw = {
        "binding_id": BINDING,
        "remote_account_id": ACCOUNT,
        "resource": "transactions",
        "pages": [_txn_page("transactions_page_1")],
        "state": "incomplete",
        "schema_version": "s",
    }
    with pytest.raises(CommitVetoed):
        repo.record_observation(run, before_commit=lambda: "paused", **kw)
    assert db.rows("source_fetch_coverage") == [] and db.rows("source_payloads") == []
    repo.record_observation(run, before_commit=lambda: None, **kw)
    assert len(db.rows("source_fetch_coverage")) == 1


def test_claim_refused_while_another_worker_holds_the_advisory_lock(repo, db):
    db.lock_result = 0
    with pytest.raises(SyncRunInFlight):
        _claim(repo)
    assert db.rows("source_sync_runs") == []
    assert any("GET_LOCK" in s for s, _ in db.statements)

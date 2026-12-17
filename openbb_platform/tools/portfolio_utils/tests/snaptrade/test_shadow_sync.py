"""FS-024 (#1565): shadow sync orchestration into the source mirror.

Offline only: a routing fake transport serves the synthetic FS-006 fixtures
through the real FS-008 read stack (``build_reader``, cost guard included),
the FS-017 control plane is the in-memory one and the mirror is the SQLite
fake with the FS-010 schema. The autouse FS-006 harness blocks sockets.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import ast
import logging
import os
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from portfolio_utils.portfolio_db.connector_control import (
    Binding,
    ConnectorControl,
    ConsentRecord,
    InMemoryControlRepository,
    InMemoryJobQueue,
)
from portfolio_utils.portfolio_db.mapping import (
    InMemoryMappingRepository,
    MappingEngine,
    SourceLink,
)
from portfolio_utils.snaptrade import (
    PersonalApiKey,
    TransportResponse,
    sync as sync_mod,
)
from portfolio_utils.snaptrade.client import SnapTradeReadClient
from portfolio_utils.snaptrade.ratelimit import RateLimitTracker
from portfolio_utils.snaptrade.retry import ResilientReader, RetryPolicy, build_reader
from portfolio_utils.snaptrade.sync import MappingEngineScope, ShadowSync, SyncConfig
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm
from portfolio_utils.snaptrade_cache.repository import MirrorRepository, StoragePolicy

from .adapter_support import CANARY_CLIENT_ID, CANARY_CONSUMER_KEY
from .isolation import CANARY_AMOUNT, CANARY_SECRETS, CANARY_SYMBOL, FIXTURES_DIR
from .mirror_fakedb import FakeMirrorDB
from .resilience_support import FakeClock

OWNER = "owner-1"
BINDING = "11111111-1111-4111-8111-111111111111"
CONSENT = "22222222-2222-4222-8222-222222222222"
A101 = "00000000-0000-4000-8000-000000000101"  # initial syncs done
A102 = "00000000-0000-4000-8000-000000000102"  # initial syncs in progress
A103 = "00000000-0000-4000-8000-000000000103"  # discovered, not mapped
BALANCES_ACCOUNT = A101
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ALL = ("accounts", "balances", "positions", "transactions")
TXN_PAGES = {
    0: "transactions_page_1",
    4: "transactions_page_2",
    8: "transactions_page_3",
}


def _raw(relative: str) -> bytes:
    return (FIXTURES_DIR / relative).read_bytes()


def _ok(body: bytes) -> TransportResponse:
    return TransportResponse(200, {"Content-Type": "application/json"}, body)


def _err(status: int) -> TransportResponse:
    return TransportResponse(status, {"Content-Type": "application/json"}, b"{}")


CONNECTIONS = (
    b'[{"id": "00000000-0000-4000-8000-000000000201", "disabled": false},'
    b' {"id": "00000000-0000-4000-8000-000000000202", "disabled": false},'
    b' {"id": "00000000-0000-4000-8000-000000000203", "disabled": false}]'
)


class RoutingTransport:
    """Serves fixtures by path; ``hooks[path_suffix]`` may override a route."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.connections = CONNECTIONS
        self.positions = "positions/positions_all.json"
        self.hooks: dict[str, Callable[[dict], TransportResponse | None]] = {}

    def send(self, method, url, headers, body, timeout):  # noqa: ARG002
        parts = urlsplit(url)
        path = re.sub(r"^/api/v1", "", parts.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.calls.append((method, path, query))
        for suffix, hook in self.hooks.items():
            if path.endswith(suffix):
                resp = hook(query)
                if resp is not None:
                    return resp
        if path == "/authorizations":
            return _ok(self.connections)
        if path == "/accounts":
            return _ok(_raw("accounts/accounts_list.json"))
        if path.endswith("/positions/all"):
            return _ok(_raw(self.positions))
        if path.endswith("/balances/v2"):
            # The fixture names one account; answer for the requested one.
            body = _raw("balances_v2/balances_v2.json")
            return _ok(
                body.replace(BALANCES_ACCOUNT.encode(), path.split("/")[2].encode())
            )
        if path.endswith("/transactions"):
            name = TXN_PAGES.get(int(query.get("offset", "0")))
            return _ok(_raw(f"transactions/{name}.json")) if name else _err(500)
        return _err(404)

    def paths(self) -> list[str]:
        return [p for _, p, _ in self.calls]


class Keys:
    """Random keys per test, never from the environment."""

    def __init__(self) -> None:
        self._enc, self._addr = os.urandom(32), os.urandom(32)

    def active_key_id(self) -> str:
        return "k1"

    def encryption_key(self, key_id: str) -> bytes:
        return self._enc

    def addressing_key(self) -> bytes:
        return self._addr


class World:
    """Everything one test needs, all fakes."""

    def __init__(
        self, tmp: Path, resources=ALL, included=(A101, A102), excluded=(A103,)
    ) -> None:
        self.db = FakeMirrorDB(tmp / "mirror.sqlite")
        self.mirror = MirrorRepository(self.db.connect, Keys(), StoragePolicy(10**12))
        self.transport = RoutingTransport()
        clock = FakeClock()
        self.reader = build_reader(
            PersonalApiKey(
                client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY
            ),
            transport=self.transport,
            clock=clock,
            sleep=clock.sleep,
            rng=lambda: 0.0,
            policy=RetryPolicy(),
        )
        self.repo = InMemoryControlRepository()
        # DDL state and the worker tests' credential reference (FS-038 #1579)
        self.repo.add_binding(
            Binding(BINDING, OWNER, "snaptrade", "ready"), "snaptrade-key-1"
        )
        self.repo.record_consent(
            ConsentRecord(
                CONSENT,
                OWNER,
                "snaptrade",
                "v1",
                tuple(sorted(resources)),
                NOW - timedelta(days=1),
            )
        )
        self.control = ConnectorControl(
            self.repo, InMemoryJobQueue(), clock=lambda: NOW
        )
        self.mapping = InMemoryMappingRepository()
        links = [(r, "included") for r in included]
        links += [(r, "excluded") for r in excluded if r not in included]
        for i, (remote, state) in enumerate(links):
            self.mapping.add_link(
                SourceLink(
                    f"link-{i}",
                    OWNER,
                    f"acct-{i}",
                    f"snaptrade:{BINDING}:{remote}",
                    BINDING,
                    remote,
                    state,
                    f"dec-{i}",
                    NOW - timedelta(days=2),
                )
            )
        self.sync = ShadowSync(
            self.reader,
            self.mirror,
            self.control,
            MappingEngineScope(MappingEngine(self.mapping)),
            config=SyncConfig(page_size=4),
            clock=lambda: NOW,
            locks=sync_mod._BindingLocks(),
        )

    def job(self, resources=ALL):
        return self.control.request_sync(OWNER, "snaptrade", resources)

    def coverage(self, resource=None, account=None) -> list[dict]:
        rows = self.db.rows("source_fetch_coverage")
        return [
            r
            for r in rows
            if (resource is None or r["resource"] == resource)
            and (account is None or r["remote_account_id"] == account)
        ]

    def run_row(self, run_id: str) -> dict:
        (row,) = self.db.rows("source_sync_runs", "id = ?", (run_id,))
        return row


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# -- scope -------------------------------------------------------------------------


def test_happy_path_reads_only_mapped_approved_accounts(world):
    report = world.sync.run(world.job())
    assert report.outcome == "complete"
    paths = world.transport.paths()
    touched = {p.split("/")[2] for p in paths if p.startswith("/accounts/")}
    assert touched == {A101, A102}
    assert "/authorizations" in paths and "/accounts" in paths
    assert report.counters["accounts_in_scope"] == 2
    assert report.counters["accounts_unmapped"] == 3
    batches = world.db.rows("source_snapshot_batches")
    assert sorted(
        (b["remote_account_id"], b["resource"], b["completion_state"]) for b in batches
    ) == [
        (A101, "balances_v2", "complete"),
        (A101, "positions_all", "complete"),
        (A102, "balances_v2", "complete"),
        (A102, "positions_all", "complete"),
    ]


def test_full_run_completes_and_records_txn_watermark_only_when_history_is_loaded(
    world,
):
    report = world.sync.run(world.job())
    assert report.outcome == "complete"
    assert world.run_row(report.run_id)["state"] == "complete"
    (c101,) = world.coverage("transactions", A101)
    (c102,) = world.coverage("transactions", A102)
    window_end = (NOW.date() - timedelta(days=1)).isoformat()
    assert (c101["state"], c101["page_count"], c101["complete_through"]) == (
        "complete",
        3,
        window_end,
    )
    assert c101["initial_sync_state"] == "done"
    # A102's provider history is still loading: complete pages, unknown watermark.
    assert (c102["state"], c102["complete_through"], c102["initial_sync_state"]) == (
        "complete",
        None,
        "in_progress",
    )


def test_resources_not_in_the_job_are_never_fetched(tmp_path):
    w = World(tmp_path, resources=("positions",))
    report = w.sync.run(w.job(("positions",)))
    assert report.outcome == "complete"
    assert all(p.endswith("/positions/all") for p in w.transport.paths())
    assert {r["resource"] for r in w.db.rows("source_snapshot_batches")} == {
        "positions_all"
    }


def test_without_discovery_only_included_accounts_are_read(tmp_path):
    w = World(tmp_path, resources=("balances",), included=(A103,))
    w.sync.run(w.job(("balances",)))
    assert w.transport.paths() == [f"/accounts/{A103}/balances/v2"]


def test_included_account_missing_from_provider_is_unverified_not_zero(tmp_path):
    ghost = "00000000-0000-4000-8000-000000000999"
    w = World(tmp_path, included=(A101, ghost))
    report = w.sync.run(w.job())
    assert report.outcome == "incomplete"
    assert report.counters["accounts_missing"] == 1
    (cov,) = w.coverage("accounts", ghost)
    assert (cov["state"], cov["error_class"]) == ("unverified", "account_missing")
    assert not [p for p in w.transport.paths() if ghost in p]


# -- control plane: kill switch and policy epoch -----------------------------------


def test_stale_epoch_before_the_run_fetches_nothing(world):
    job = world.job()
    world.control.pause(OWNER, "snaptrade")
    world.control.resume(OWNER, "snaptrade")  # epoch moved on
    report = world.sync.run(job)
    assert (report.outcome, report.reason, report.run_id) == (
        "blocked",
        "stale_epoch",
        None,
    )
    assert world.transport.calls == []
    assert world.db.rows("source_sync_runs") == []


def test_kill_switch_between_pages_stops_without_a_partial_batch(world):
    def pause_on_first_txn_page(query):
        if query.get("offset") == "0":
            world.control.pause(OWNER, "snaptrade")

    world.transport.hooks["/transactions"] = pause_on_first_txn_page
    report = world.sync.run(world.job())
    assert (report.outcome, report.reason) == ("paused", "paused")
    row = world.run_row(report.run_id)
    assert (row["state"], row["error_class"]) == ("paused", "paused")
    txn_calls = [q for _, p, q in world.transport.calls if p.endswith("/transactions")]
    assert len(txn_calls) == 1  # page 2 was never requested
    assert world.coverage("transactions") == []  # fetched page discarded
    batches = world.db.rows("source_snapshot_batches")
    assert batches and all(b["committed_at"] for b in batches)
    assert all(b["completion_state"] == "complete" for b in batches)


def test_revoke_between_resources_cancels(world):
    def revoke(_query):
        world.control.revoke_consent(OWNER, "snaptrade")

    world.transport.hooks["/positions/all"] = revoke
    report = world.sync.run(world.job())
    assert report.outcome == "cancelled"
    assert report.reason in ("consent_required", "stale_epoch")
    assert not [p for p in world.transport.paths() if p.endswith("/balances/v2")]
    assert world.run_row(report.run_id)["state"] == "cancelled"


# -- failure injection at every page -----------------------------------------------


@pytest.mark.parametrize("bad_offset", [0, 4, 8])
@pytest.mark.parametrize("failure", ["http_500", "malformed"])
def test_failure_at_any_page_never_advances_the_watermark(world, bad_offset, failure):
    def inject(query):
        if int(query.get("offset", "0")) == bad_offset:
            if failure == "http_500":
                return _err(500)
            return _ok(_raw("transactions/transactions_malformed_page.json"))
        return None

    world.transport.hooks["/transactions"] = inject
    report = world.sync.run(world.job())
    assert report.outcome == "incomplete"
    assert world.run_row(report.run_id)["state"] == "incomplete"
    for cov in world.coverage("transactions"):
        assert cov["state"] in ("incomplete", "error")
        assert cov["complete_through"] is None
        assert cov["error_class"]


def test_positions_fetch_failure_is_recorded_and_run_incomplete(world):
    world.transport.hooks["/positions/all"] = lambda _q: _err(500)
    report = world.sync.run(world.job())
    assert report.outcome == "incomplete"
    covs = world.coverage("positions_all")
    assert {c["state"] for c in covs} == {"error"}
    assert not [
        b
        for b in world.db.rows("source_snapshot_batches")
        if b["resource"] == "positions_all"
    ]


# -- clocks, freshness and no-change ------------------------------------------------


def test_clocks_are_separate_and_unknown_stays_unknown(world):
    world.transport.positions = "positions/positions_missing_freshness.json"
    report = world.sync.run(world.job(("positions", "balances")))
    pos = [o for o in report.resources if o.resource == "positions_all"]
    assert pos and all(o.provider_as_of is None for o in pos)
    assert all(
        o.requested_at == NOW and o.effective_date is None for o in report.resources
    )
    rows = [
        b
        for b in world.db.rows("source_snapshot_batches")
        if b["resource"] == "positions_all"
    ]
    assert all(r["source_as_of"] is None and r["retrieved_at"] for r in rows)
    bal = [
        b
        for b in world.db.rows("source_snapshot_batches")
        if b["resource"] == "balances_v2"
    ]
    assert all(b["source_as_of"] for b in bal)


def test_no_change_when_provider_data_is_not_newer(world):
    first = world.sync.run(world.job(("positions",)))
    assert first.outcome == "complete"
    second = world.sync.run(world.job(("positions",)))
    assert second.outcome == "complete"
    assert second.counters["no_change"] == 2
    assert len(world.db.rows("source_snapshot_batches")) == 2  # first run only
    covs = [
        c for c in world.coverage("positions_all") if c["sync_run_id"] == second.run_id
    ]
    assert all(c["batch_id"] for c in covs)
    assert all(o.state == "no_change" for o in second.resources)


def test_newer_provider_data_writes_a_new_generation(world):
    world.sync.run(world.job(("positions",)))
    body = _raw("positions/positions_all.json").replace(
        b"2026-12-15T21:00:00Z", b"2026-12-16T21:00:00Z"
    )
    assert body != _raw("positions/positions_all.json")
    world.transport.hooks["/positions/all"] = lambda _q: _ok(body)
    second = world.sync.run(world.job(("positions",)))
    assert second.counters["no_change"] == 0
    assert len(world.db.rows("source_snapshot_batches")) == 4


def test_unknown_as_of_is_never_claimed_as_no_change(world):
    world.transport.positions = "positions/positions_missing_freshness.json"
    world.sync.run(world.job(("positions",)))
    second = world.sync.run(world.job(("positions",)))
    assert second.counters["no_change"] == 0


def test_disabled_connection_is_unverified_and_never_a_new_generation(world):
    world.transport.connections = CONNECTIONS.replace(
        b'"disabled": false}', b'"disabled": true}', 1
    )
    report = world.sync.run(world.job())
    assert report.outcome == "incomplete"
    assert report.counters["connection_disabled"] == 6  # 2 accounts x 3 resources
    assert world.db.rows("source_snapshot_batches") == []
    assert {c["state"] for c in world.coverage("transactions")} == {"unverified"}


# -- single flight and crash safety -------------------------------------------------


def test_single_flight_in_process(world):
    inner: list = []

    def reenter(_query):
        if not inner:
            inner.append(world.sync.run(world.job(("positions",))))

    world.transport.hooks["/positions/all"] = reenter
    outer = world.sync.run(world.job())
    assert inner[0].outcome == "in_flight"
    assert outer.outcome == "complete"
    # The in-process lock answered: the inner job never reached the mirror.
    claims = [s for s, _ in world.db.statements if s.rstrip().endswith("FOR UPDATE")]
    assert len(claims) == 1


def test_single_flight_across_workers_via_the_mirror(world):
    world.mirror.claim_sync_run(
        binding_id=BINDING,
        consent_policy_id=CONSENT,
        policy_epoch=1,
        requested_by="owner",
        scope={},
    )
    report = world.sync.run(world.job())
    assert report.outcome == "in_flight"
    assert world.transport.calls == []


def test_mirror_unavailable_means_nothing_is_fetched(world):
    world.db.fail_on = "INSERT INTO source_sync_runs"
    report = world.sync.run(world.job())
    assert (report.outcome, report.reason) == ("failed", "mirror_unavailable")
    assert world.transport.calls == []


def test_mirror_lost_mid_run_stops_before_the_next_fetch(world):
    def drop_db(_query):
        world.db.fail_on = "heartbeat_at"

    world.transport.hooks["/positions/all"] = drop_db
    report = world.sync.run(world.job())
    assert report.outcome == "failed"
    assert report.reason == "mirror_unavailable"
    assert sum(p.endswith("/positions/all") for p in world.transport.paths()) == 1


# -- cost guard, canonical boundary, logs -------------------------------------------


def test_reader_without_cost_guard_is_refused(world):
    client = SnapTradeReadClient(
        PersonalApiKey(client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY),
        transport=world.transport,
    )
    bare = ResilientReader(client, tracker=RateLimitTracker(clock=lambda: 0.0))
    with pytest.raises(TypeError):
        ShadowSync(bare, world.mirror, world.control, MappingEngineScope(None))


def test_writes_only_mirror_tables(world):
    world.sync.run(world.job())
    mirror_tables = {t.name for t in mm.TABLES}
    for sql, _ in world.db.statements:
        for table in re.findall(r"(?:INSERT INTO|UPDATE)\s+(\w+)", sql):
            assert table in mirror_tables
    assert all("openbb_portfolio" not in sql for sql, _ in world.db.statements)


def test_sync_module_never_imports_canonical_publishers():
    tree = ast.parse(Path(sync_mod.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    canonical = {m for m in imported if "portfolio_db" in m}
    assert canonical == {"..portfolio_db.connector_control"}
    assert not any(
        "reconcil" in m or "publication" in m or "migrate" in m for m in imported
    )


def test_logs_carry_counts_and_codes_only(world, caplog):
    with caplog.at_level(logging.DEBUG):
        world.sync.run(world.job())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "shadow sync outcome=complete" in text
    for secret in (*CANARY_SECRETS, CANARY_AMOUNT, CANARY_SYMBOL, A101, A102, OWNER):
        assert secret not in text


def test_account_list_that_does_not_normalize_fails_closed(world):
    # A non-string account id: the FS-014 normalizer refuses the list.
    world.transport.hooks["/accounts"] = lambda _q: _ok(b'[{"id": 5}]')
    report = world.sync.run(world.job())
    assert report.outcome == "incomplete"
    (cov,) = world.coverage("accounts", sync_mod.BINDING_SCOPE)
    assert (cov["state"], cov["error_class"]) == ("error", "malformed_page")
    assert not [p for p in world.transport.paths() if p.startswith("/accounts/")]


def test_worker_that_loses_the_claim_race_reports_in_flight_once(world):
    from .mirror_fakedb import FakeOperationalError

    world.db.fail_on = "FOR UPDATE"
    world.db.fail_exc = FakeOperationalError(1213, "Deadlock found")
    report = world.sync.run(world.job())
    assert (report.outcome, report.reason, report.run_id) == (
        "in_flight",
        "in_flight",
        None,
    )
    assert world.transport.calls == []
    claims = [s for s, _ in world.db.statements if "FOR UPDATE" in s]
    assert len(claims) == 1  # no retry storm


def test_pause_while_positions_read_is_in_flight_commits_nothing(world):
    def pause_mid_read(_query):
        world.control.pause(OWNER, "snaptrade")  # response still arrives

    world.transport.hooks["/positions/all"] = pause_mid_read
    report = world.sync.run(world.job())
    assert (report.outcome, report.reason) == ("paused", "paused")
    assert world.db.rows("source_snapshot_batches") == []
    assert world.coverage("positions_all") == []
    assert world.run_row(report.run_id)["state"] == "paused"


def test_revoke_while_last_transactions_page_is_in_flight_commits_nothing(world):
    def revoke_on_last_page(query):
        if query.get("offset") == "8":
            world.control.revoke_consent(OWNER, "snaptrade")

    world.transport.hooks["/transactions"] = revoke_on_last_page
    report = world.sync.run(world.job())
    assert report.outcome == "cancelled"
    # All three pages were fetched, but the window was never committed.
    assert world.coverage("transactions") == []
    assert world.run_row(report.run_id)["state"] == "cancelled"


def test_epoch_bump_while_balances_in_flight_is_rolled_back(world):
    def bump(_query):
        world.control.pause(OWNER, "snaptrade")
        world.control.resume(OWNER, "snaptrade")  # unpaused, but a new epoch

    world.transport.hooks["/balances/v2"] = bump
    report = world.sync.run(world.job())
    assert (report.outcome, report.reason) == ("cancelled", "stale_epoch")
    assert not [
        b
        for b in world.db.rows("source_snapshot_batches")
        if b["resource"] == "balances_v2"
    ]

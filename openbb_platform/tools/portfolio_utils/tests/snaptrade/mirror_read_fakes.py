"""In-memory stand-in for the restricted mirror read session (#1561, FS-020).

Synthetic values only. The fake honours the SQL session contract: every read
is filtered on ``binding_id``, capabilities return the latest observed
revision only, pages are keyset ordered and at most ``limit + 1`` rows return.
"""

# ruff: noqa: D101, D102, D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from portfolio_utils.portfolio_db.read_api.errors import Unavailable

OWNER = "00000000-0000-4000-8000-000000000001"
BINDING = "30000000-0000-4000-8000-000000000001"
OTHER_BINDING = "30000000-0000-4000-8000-000000000002"
REMOTE_ACCOUNT = "rem-acct-synthetic-0001"
RUN_1 = "40000000-0000-4000-8000-000000000001"
RUN_2 = "40000000-0000-4000-8000-000000000002"
OTHER_RUN = "40000000-0000-4000-8000-000000000009"
BATCH = "50000000-0000-4000-8000-000000000001"
OTHER_BATCH = "50000000-0000-4000-8000-000000000009"
NOW = datetime(2026, 12, 17, 12, 0, 0)
SENTINEL = date(1000, 1, 1)


def run(rid: str, binding: str, state: str, queued: datetime, **kw: Any) -> dict:
    row = {
        "id": rid,
        "binding_id": binding,
        "requested_by": "owner",
        "state": state,
        "attempts": 1,
        "policy_epoch": 3,
        "counters": '{"pages": 4, "requests": 5, "market_value": 1234}',
        "error_class": None,
        "queued_at": queued,
        "started_at": queued,
        "heartbeat_at": None,
        "finished_at": queued if state == "complete" else None,
    }
    row.update(kw)
    return row


def capability(cid: int, binding: str, resource: str, rev: int, **kw: Any) -> dict:
    row = {
        "id": cid,
        "binding_id": binding,
        "remote_account_id": REMOTE_ACCOUNT,
        "resource": resource,
        "observed_revision": rev,
        "support_state": "verified_supported",
        "supported_fields": '["units", "price"]',
        "history_limit_days": 365,
        "evidence_kind": "probe",
        "evidence_at": NOW,
    }
    row.update(kw)
    return row


def coverage(cid: int, binding: str, resource: str, **kw: Any) -> dict:
    row = {
        "id": cid,
        "binding_id": binding,
        "remote_account_id": REMOTE_ACCOUNT,
        "resource": resource,
        "window_start": SENTINEL,
        "window_end": SENTINEL,
        "returned_start": None,
        "returned_end": None,
        "batch_id": BATCH,
        "state": "complete",
        "complete_through": date(2026, 12, 16),
        "page_count": 2,
        "initial_sync_state": "done",
        "sync_run_id": RUN_1,
        "error_class": None,
        "recorded_at": NOW,
    }
    row.update(kw)
    return row


def batch(bid: str, binding: str, **kw: Any) -> dict:
    row = {
        "id": bid,
        "binding_id": binding,
        "remote_account_id": REMOTE_ACCOUNT,
        "resource": "positions_all",
        "sync_run_id": RUN_1,
        "source_as_of": NOW,
        "retrieved_at": NOW,
        "completion_state": "complete",
        "page_count": 2,
        "row_count": 7,
        "schema_version": "v1",
        "adapter_version": "a1",
        "committed_at": NOW,
        "has_payload_set": 1,
    }
    row.update(kw)
    return row


@dataclass
class MirrorStore:
    runs: list[dict] = field(default_factory=list)
    capabilities: list[dict] = field(default_factory=list)
    coverage: list[dict] = field(default_factory=list)
    batches: list[dict] = field(default_factory=list)
    unavailable: bool = False
    calls: list[str] = field(default_factory=list)


def seeded_store() -> MirrorStore:
    t1, t2 = datetime(2026, 12, 16, 8, 0), datetime(2026, 12, 17, 8, 0)
    return MirrorStore(
        runs=[
            run(RUN_1, BINDING, "complete", t1),
            run(RUN_2, BINDING, "failed", t2, error_class="rate_limited"),
            run(OTHER_RUN, OTHER_BINDING, "complete", t2),
        ],
        capabilities=[
            capability(1, BINDING, "positions", 1, support_state="unverified"),
            capability(2, BINDING, "positions", 2),
            capability(3, BINDING, "orders", 1, support_state="unsupported"),
            capability(4, OTHER_BINDING, "positions", 1),
            capability(5, BINDING, "accounts", 1, remote_account_id=""),
        ],
        coverage=[
            coverage(1, BINDING, "positions_all"),
            coverage(2, BINDING, "balances_v2", state="verified_empty"),
            coverage(3, OTHER_BINDING, "positions_all"),
            coverage(
                4,
                BINDING,
                "transactions",
                window_start=date(2026, 1, 1),
                window_end=date(2026, 12, 16),
                returned_start=date(2026, 1, 2),
                returned_end=date(2026, 12, 15),
            ),
        ],
        batches=[batch(BATCH, BINDING), batch(OTHER_BATCH, OTHER_BINDING)],
    )


class FakeSession:
    def __init__(self, store: MirrorStore) -> None:
        self.store = store

    def capabilities(self, binding_id: str, after: int | None, limit: int):
        self.store.calls.append("capabilities")
        rows = [r for r in self.store.capabilities if r["binding_id"] == binding_id]
        latest: dict[tuple, dict] = {}
        for r in rows:
            key = (r["remote_account_id"], r["resource"])
            if (
                key not in latest
                or r["observed_revision"] > latest[key]["observed_revision"]
            ):
                latest[key] = r
        out = sorted(latest.values(), key=lambda r: r["id"])
        out = [r for r in out if after is None or r["id"] > after]
        return out[: limit + 1]

    def coverage(self, binding_id, resource, before, limit):
        self.store.calls.append("coverage")
        rows = [
            r
            for r in self.store.coverage
            if r["binding_id"] == binding_id
            and (resource is None or r["resource"] == resource)
            and (before is None or r["id"] < before)
        ]
        return sorted(rows, key=lambda r: r["id"], reverse=True)[: limit + 1]

    def sync_runs(self, binding_id, before, limit):
        self.store.calls.append("sync_runs")
        rows = [r for r in self.store.runs if r["binding_id"] == binding_id]
        rows.sort(key=lambda r: (r["queued_at"], r["id"]), reverse=True)
        if before is not None:
            rows = [r for r in rows if (r["queued_at"], r["id"]) < before]
        return rows[: limit + 1]

    def sync_summary(self, binding_id):
        self.store.calls.append("sync_summary")
        rows = [r for r in self.store.runs if r["binding_id"] == binding_id]
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        done = [r["finished_at"] for r in rows if r["state"] == "complete"]
        return {"state_counts": counts, "last_success_at": max(done, default=None)}

    def receipt(self, binding_id, receipt_id):
        self.store.calls.append("receipt")
        for r in self.store.batches:
            if r["binding_id"] == binding_id and r["id"] == receipt_id:
                return r
        return None


class FakeMirrorRepository:
    def __init__(self, store: MirrorStore) -> None:
        self.store = store

    @contextmanager
    def session(self) -> Iterator[FakeSession]:
        if self.store.unavailable:
            raise Unavailable()
        yield FakeSession(self.store)

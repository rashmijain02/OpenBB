"""In-memory stand-in for the ``openbb_portfolio`` tables the snapshot publisher touches.

It dispatches on the publisher's named SQL constants (never on free SQL text), keeps
committed and in-transaction state apart, and restores on rollback, so unit tests
can check atomicity, supersession and replay offline. The live test
(``test_snapshot_publisher_live.py``) checks the same flows on MySQL 8.4.
"""

# ruff: noqa: D101, D102, D103, D107

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from portfolio_utils.portfolio_db.publish import snapshots as sp

from . import interval_fakes

DEFAULT_POLICY = "auto-policy-open"


class DuplicateKey(Exception):
    """Mimics ``pymysql.IntegrityError`` (errno 1062)."""

    def __init__(self) -> None:
        super().__init__(1062, "duplicate entry")


@dataclass
class State:
    epochs: dict[str, list[int]] = field(default_factory=dict)
    decisions: dict[tuple[str, str], tuple[str, str, int]] = field(default_factory=dict)
    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    positions: list[dict[str, Any]] = field(default_factory=list)
    balances: list[dict[str, Any]] = field(default_factory=list)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    generations: dict[str, dict[str, Any]] = field(default_factory=dict)
    intervals: list[dict[str, Any]] = field(default_factory=list)  # #1643
    lineage: list[dict[str, Any]] = field(default_factory=list)
    privacy: list[dict[str, Any]] = field(default_factory=list)
    # FS-038 connector fence: the owner's SnapTrade binding states and consent.
    connector_states: list[str] = field(default_factory=lambda: ["ready"])
    consent_active: bool = True
    consent_age_days: int = 1  # days before the publisher's "now"
    # approval_policies.effective_to by id (#1578): None is open; an
    # ``auto_policy`` decision seeded without a policy names DEFAULT_POLICY
    policies: dict[str, Any] = field(default_factory=lambda: {DEFAULT_POLICY: None})
    # FS-039 erasure fence: (tombstone id, binding id) rows and binding ids.
    tombstones: list[tuple[str, str]] = field(default_factory=list)
    ledger_anchor: tuple[int, str] | None = None  # #1637 (count, tail hash)
    binding_ids: list[str] = field(default_factory=lambda: ["bind-1"])
    # #1630: source kinds of the account's open included account_source_links
    link_kinds: list[str] = field(default_factory=lambda: ["snaptrade"])
    link_params: list[tuple] = field(default_factory=list)


class Cursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []
        self.rowcount = 0

    # -- helpers -----------------------------------------------------------
    @property
    def s(self) -> State:
        return self.conn.work

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def executemany(self, sql: str, seq) -> None:
        for params in seq:
            self.execute(sql, params)

    def execute(self, sql: str, params: Any = None) -> None:  # noqa: PLR0912
        conn = self.conn
        conn.log.append(sql)
        if conn.in_txn is False and sql not in sp.SESSION_SQL:
            conn.autocommitted.append(sql)
        self._rows, self.rowcount = [], 0
        s = self.s
        if interval_fakes.handle(s, self, sql, params):  # #1643
            return
        if sql == sp.SQL_DATABASE:
            self._rows = [(conn.database,)]
        elif sql == sp.SQL_SQL_MODE:
            self._rows = [(conn.sql_mode,)]
        elif sql == sp.SQL_ISOLATION:
            conn.isolation_set += 1
        elif sql == sp.SQL_LOCK_CHAIN:
            owner, account, resource = params
            chain = [
                g
                for g in s.generations.values()
                if (g["owner_id"], g["account_id"], g["resource"])
                == (owner, account, resource)
            ]
            chain.sort(key=lambda g: g["generation_no"], reverse=True)
            self._rows = [
                (
                    g["id"],
                    g["generation_no"],
                    g["effective_marker"],
                    g["valid_as_of"],
                    g["snapshot_id"],
                )
                for g in chain[:1]
            ]
        elif sql == sp.SQL_LOCK_EFFECTIVE:  # #1640: effective below the head
            owner, account, resource = params
            self._rows = [
                (
                    g["id"],
                    g["generation_no"],
                    g["effective_marker"],
                    g["valid_as_of"],
                    g["snapshot_id"],
                )
                for g in s.generations.values()
                if (g["owner_id"], g["account_id"], g["resource"])
                == (owner, account, resource)
                and g["effective_marker"] == 1
            ]
        elif sql == sp.SQL_SNAPSHOT_OBSERVED:
            owner, sid = params
            snap = s.snapshots.get(sid)
            if snap and snap["owner_id"] == owner:
                self._rows = [(snap["observed_at"],)]
        elif sql == sp.SQL_RECEIPT:
            owner, target, sha = params
            self._rows = [
                (r["id"], r["status"])
                for r in s.receipts.values()
                if (r["owner_id"], r["target"], r["candidate_sha256"])
                == (owner, target, sha)
            ]
        elif sql == sp.SQL_REPLAY_SNAPSHOT:
            owner, account, resource, source_kind, sha = params
            self._rows = [
                (k, v["row_count"])
                for k, v in s.snapshots.items()
                if (
                    v["owner_id"],
                    v["account_id"],
                    v["resource"],
                    v["source_kind"],
                    v["candidate_sha256"],
                )
                == (owner, account, resource, source_kind, sha)
            ]
        elif sql == sp.SQL_REPLAY_GENERATION:
            owner, receipt = params
            self._rows = [
                (g["id"], g["generation_no"])
                for g in s.generations.values()
                if g["owner_id"] == owner and g["receipt_id"] == receipt
            ]
        elif sql == sp.SQL_EPOCHS:
            self._rows = [(e,) for e in s.epochs.get(params[0], [])]
        elif sql == sp.SQL_TOMBSTONES:
            self._rows = list(s.tombstones)
        elif sql == sp.SQL_LEDGER_ANCHOR:
            self._rows = [s.ledger_anchor] if s.ledger_anchor else []
        elif sql == sp.SQL_BINDING_IDS:
            self._rows = [(b,) for b in s.binding_ids]
        elif sql == sp.SQL_CONNECTOR_STATES:
            self._rows = [(st,) for st in s.connector_states]
        elif sql == sp.SQL_SOURCE_LINK_KINDS:
            s.link_params.append(tuple(params))
            self._rows = [(k,) for k in s.link_kinds]
        elif sql == sp.SQL_ACTIVE_CONSENT:
            self._rows = []
            if s.consent_active:
                now = self.conn.fence_now or datetime.now(timezone.utc)
                approved = now.replace(tzinfo=None) - timedelta(days=s.consent_age_days)
                self._rows = [(approved,)]
        elif sql == sp.SQL_APPROVAL:
            owner, decision = params
            row = s.decisions.get((owner, decision))
            self._rows = [row] if row else []
        elif sql == sp.SQL_OWNER_REVIEW:
            owner, decision = params
            row = s.decisions.get((owner, decision))
            if row:
                by = self.conn.decided_by.get(decision, "owner")
                # default: the owner reviewed the candidate its ref names (#1626)
                default = row[1].split(":", 1)[-1] if by == "owner" else None
                self._rows = [(by, self.conn.review.get(decision, default))]
        elif sql == sp.SQL_DECISION_POLICY:
            owner, decision = params
            if (owner, decision) in s.decisions:
                self._rows = [
                    (
                        self.conn.decided_by.get(decision, "owner"),
                        self.conn.decision_policy.get(decision),
                    )
                ]
        elif sql == sp.SQL_POLICY_OPEN:
            _owner, pid = params
            if pid in s.policies:
                self._rows = [(s.policies[pid],)]
        elif sql == sp.SQL_REF_DECISIONS:
            owner, ref = params
            rows = []
            for (o, did), d in s.decisions.items():
                if o != owner or d[1] != ref:
                    continue
                by = self.conn.decided_by.get(did, "owner")
                # default: the owner reviewed the candidate its ref names (#1626)
                default = d[1].split(":", 1)[-1] if by == "owner" else None
                rows.append((did, d[0], by, "none", self.conn.review.get(did, default)))
            self._rows = sorted(rows)
        elif sql == sp.SQL_INSERT_SNAPSHOT:
            cols = sp.SNAPSHOT_COLUMNS
            rec = dict(zip(cols, params))
            for other in s.snapshots.values():
                if all(
                    other[k] == rec[k]
                    for k in (
                        "account_id",
                        "resource",
                        "source_kind",
                        "candidate_sha256",
                    )
                ):
                    raise DuplicateKey()
            s.snapshots[rec["id"]] = rec
        elif sql == sp.SQL_INSERT_POSITION:
            s.positions.append(dict(zip(sp.POSITION_COLUMNS, params)))
        elif sql == sp.SQL_INSERT_BALANCE:
            s.balances.append(dict(zip(sp.BALANCE_COLUMNS, params)))
        elif sql == sp.SQL_INSERT_RECEIPT:
            rec = dict(zip(sp.RECEIPT_COLUMNS, params))
            for other in s.receipts.values():
                if all(
                    other[k] == rec[k]
                    for k in ("owner_id", "target", "candidate_sha256")
                ):
                    raise DuplicateKey()
            json.loads(rec["record_counts"])
            s.receipts[rec["id"]] = rec
        elif sql == sp.SQL_SUPERSEDE:
            when, owner, gid = params
            g = s.generations.get(gid)
            if g and g["owner_id"] == owner and g["effective_marker"] == 1:
                g["effective_marker"] = None
                g["superseded_at"] = when
                self.rowcount = 1
        elif sql == sp.SQL_INSERT_GENERATION:
            rec = dict(zip(sp.GENERATION_COLUMNS, params))
            rec["superseded_at"] = None
            for other in s.generations.values():
                same = (other["account_id"], other["resource"]) == (
                    rec["account_id"],
                    rec["resource"],
                )
                if same and (
                    other["generation_no"] == rec["generation_no"]
                    or (other["effective_marker"] == 1 == rec["effective_marker"])
                ):
                    raise DuplicateKey()
            s.generations[rec["id"]] = rec
        elif sql == sp.SQL_INSERT_LINEAGE:
            s.lineage.append(dict(zip(sp.LINEAGE_COLUMNS, params)))
        elif sql == sp.SQL_INSERT_PRIVACY:
            s.privacy.append(dict(zip(sp.PRIVACY_COLUMNS, params)))
        else:  # pragma: no cover - a new statement needs a handler
            raise AssertionError("unexpected SQL")


class FakeConn:
    def __init__(self, database: str = "openbb_portfolio") -> None:
        self.database = database
        self.sql_mode = "STRICT_TRANS_TABLES,NO_ZERO_DATE"
        self.committed = State()
        self.work = self.committed
        self.in_txn = False
        self.log: list[str] = []
        self.fence_now = None
        self.decided_by: dict[str, str] = {}
        self.decision_policy: dict[str, str | None] = {}
        self.review: dict[str, str | None] = {}  # owner_review_sha256 overrides
        self.autocommitted: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.isolation_set = 0
        self.fail_commit = False

    def cursor(self) -> Cursor:
        return Cursor(self)

    def begin(self) -> None:
        self.work = copy.deepcopy(self.committed)
        self.in_txn = True
        self.log.append("BEGIN")

    def commit(self) -> None:
        if self.fail_commit:
            raise ConnectionError("lost connection during commit")
        self.committed = self.work
        self.in_txn = False
        self.commits += 1
        self.log.append("COMMIT")

    def rollback(self) -> None:
        self.work = self.committed
        self.in_txn = False
        self.rollbacks += 1
        self.log.append("ROLLBACK")

    # -- seeding (committed state, outside any transaction) -----------------
    def seed_epoch(self, owner: str, epoch: int) -> None:
        self.committed.epochs.setdefault(owner, []).append(epoch)

    def seed_decision(  # pylint: disable=too-many-arguments
        self,
        owner: str,
        decision: str,
        ref: str,
        epoch: int,
        outcome="accepted",
        decided_by="owner",
        policy: str | None = None,
    ) -> None:
        self.committed.decisions[(owner, decision)] = (outcome, ref, epoch)
        self.decided_by[decision] = decided_by
        if decided_by == "auto_policy":
            self.decision_policy[decision] = policy or DEFAULT_POLICY

    def effective(self, account: str, resource: str) -> list[dict[str, Any]]:
        return [
            g
            for g in self.committed.generations.values()
            if g["account_id"] == account
            and g["resource"] == resource
            and g["effective_marker"] == 1
        ]

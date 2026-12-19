"""In-memory stand-in for the ``openbb_portfolio`` tables the activity publisher touches.

Like ``snapshot_fakes`` it dispatches on the publisher's named SQL constants (never
on free SQL text), keeps committed and in-transaction state apart and restores on
rollback, so unit tests can check atomicity, lineage and replay offline. The live
test (``test_activity_publisher_live.py``) checks the same flows on MySQL 8.4.
"""

# ruff: noqa: D101, D102, D103, D107

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from portfolio_utils.portfolio_db.publish import activities as ap

from . import interval_fakes

DEFAULT_POLICY = "auto-policy-open"


class DuplicateKey(Exception):
    """Mimics ``pymysql.IntegrityError`` (errno 1062)."""

    def __init__(self) -> None:
        super().__init__(1062, "duplicate entry")


@dataclass
class State:
    epochs: dict[str, list[int]] = field(default_factory=dict)
    decisions: dict[tuple[str, str], tuple[str, str, int, str]] = field(
        default_factory=dict
    )
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    generations: dict[str, dict[str, Any]] = field(default_factory=dict)
    intervals: list[dict[str, Any]] = field(default_factory=list)  # #1643
    activities: dict[str, dict[str, Any]] = field(default_factory=dict)
    revisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    links: list[dict[str, Any]] = field(default_factory=list)
    # #1683 activity_revision_lifecycles by revision_id
    lifecycles: dict[str, dict[str, Any]] = field(default_factory=dict)
    # #1607 activity_supersessions rows
    supersessions: list[dict[str, Any]] = field(default_factory=list)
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

    def execute(  # noqa: PLR0912,PLR0915  # pylint: disable=too-many-branches,too-many-statements
        self, sql: str, params: Any = None
    ) -> None:
        conn = self.conn
        conn.log.append(sql)
        if conn.in_txn is False and sql not in ap.SESSION_SQL:
            conn.autocommitted.append(sql)
        hook = conn.before.get(sql)
        if hook is not None:
            hook()
        self._rows, self.rowcount = [], 0
        s = self.s
        if interval_fakes.handle(s, self, sql, params):  # #1643
            return
        if sql == ap.SQL_DATABASE:
            self._rows = [(conn.database,)]
        elif sql == ap.SQL_SQL_MODE:
            self._rows = [(conn.sql_mode,)]
        elif sql == ap.SQL_ISOLATION:
            conn.isolation_set += 1
        elif sql == ap.SQL_LOCK_CHAIN:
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
        elif sql == ap.SQL_RECEIPT:
            owner, target, sha = params
            self._rows = [
                (r["id"], r["status"], r["record_counts"])
                for r in s.receipts.values()
                if (r["owner_id"], r["target"], r["candidate_sha256"])
                == (owner, target, sha)
            ]
        elif sql == ap.SQL_REPLAY_GENERATION:
            owner, receipt = params
            self._rows = [
                (g["id"], g["generation_no"])
                for g in s.generations.values()
                if g["owner_id"] == owner and g["receipt_id"] == receipt
            ]
        elif sql == ap.SQL_EPOCHS:
            self._rows = [(e,) for e in s.epochs.get(params[0], [])]
        elif sql == ap.SQL_TOMBSTONES:
            self._rows = list(s.tombstones)
        elif sql == ap.SQL_LEDGER_ANCHOR:
            self._rows = [s.ledger_anchor] if s.ledger_anchor else []
        elif sql == ap.SQL_BINDING_IDS:
            self._rows = [(b,) for b in s.binding_ids]
        elif sql == ap.SQL_CONNECTOR_STATES:
            self._rows = [(st,) for st in s.connector_states]
        elif sql == ap.SQL_SOURCE_LINK_KINDS:
            s.link_params.append(tuple(params))
            self._rows = [(k,) for k in s.link_kinds]
        elif sql == ap.SQL_ACTIVE_CONSENT:
            self._rows = []
            if s.consent_active:
                now = self.conn.fence_now or datetime.now(timezone.utc)
                approved = now.replace(tzinfo=None) - timedelta(days=s.consent_age_days)
                self._rows = [(approved,)]
        elif sql == ap.SQL_APPROVAL:
            owner, decision = params
            row = s.decisions.get((owner, decision))
            self._rows = [row[:4]] if row else []
        elif sql == ap.SQL_OWNER_REVIEW:
            owner, decision = params
            row = s.decisions.get((owner, decision))
            if row:
                self._rows = [(row[4], row[6])]
        elif sql == ap.SQL_DECISION_POLICY:
            owner, decision = params
            row = s.decisions.get((owner, decision))
            if row:
                by = row[4] if len(row) > 4 else "owner"
                self._rows = [(by, row[5] if len(row) > 5 else None)]
        elif sql == ap.SQL_POLICY_OPEN:
            _owner, pid = params
            if pid in s.policies:
                self._rows = [(s.policies[pid],)]
        elif sql == ap.SQL_REF_DECISIONS:
            owner, ref = params
            self._rows = sorted(
                (
                    did,
                    d[0],
                    d[4] if len(d) > 4 else "owner",
                    d[3],
                    d[6] if len(d) > 6 else None,
                )
                for (o, did), d in s.decisions.items()
                if o == owner and d[1] == ref
            )
        elif sql == ap.SQL_LINEAGE_LINKS:
            owner, source_kind, key = params
            self._rows = [
                (link["activity_id"],)
                for link in s.links
                if (
                    link["owner_id"],
                    link["source_kind"],
                    link["source_key"],
                    link["link_state"],
                )
                == (owner, source_kind, key, "primary")
                # #1607: a superseded activity is not the lineage head
                and not any(
                    x["old_activity_id"] == link["activity_id"] for x in s.supersessions
                )
            ]
        elif sql == ap.SQL_LOCK_ACTIVITY:
            owner, aid = params
            a = s.activities.get(aid)
            if a and a["owner_id"] == owner:
                self._rows = [tuple(a[c] for c in ap.ACTIVITY_LOCK_COLUMNS)]
        elif sql == ap.SQL_REVISIONS:
            owner, aid = params
            revs = [
                r
                for r in s.revisions.values()
                if r["owner_id"] == owner and r["activity_id"] == aid
            ]
            revs.sort(key=lambda r: r["revision_no"])
            self._rows = [
                (r["id"], r["revision_no"], r["content_sha256"]) for r in revs
            ]
        elif sql == ap.SQL_REVISION_CONTENT:
            owner, rid = params
            r = s.revisions.get(rid)
            if r and r["owner_id"] == owner:
                names = ("valid_as_of", "original_type")
                amounts = [c for n in ap.REVISION_AMOUNTS for c in (n, f"{n}_state")]
                self._rows = [
                    tuple(r[c] for c in (*names, *amounts, "currency", "description"))
                ]
        elif sql == ap.SQL_INSERT_SUPERSESSION:
            rec = dict(zip(("owner_id", *ap.SUPERSESSION_COLUMNS), params))
            old = s.activities[rec["old_activity_id"]]  # FK
            new = s.activities[rec["new_activity_id"]]  # FK
            # the #1607 BEFORE INSERT trigger
            assert old["status"] == "superseded", "old activity not retired"
            assert old["effective_revision_id"] == rec["retiring_revision_id"]
            assert new["status"] == "effective" and new["id"] != old["id"]
            assert new["account_id"] == old["account_id"]
            assert s.revisions[new["effective_revision_id"]]["revision_no"] == 1
            for other in s.supersessions:
                if other["old_activity_id"] == rec["old_activity_id"] or (
                    other["new_activity_id"] == rec["new_activity_id"]
                ):
                    raise DuplicateKey()
            s.supersessions.append(rec)
        elif sql == ap.SQL_INSERT_RECEIPT:
            rec = dict(zip(ap.RECEIPT_COLUMNS, params))
            for other in s.receipts.values():
                if all(
                    other[k] == rec[k]
                    for k in ("owner_id", "target", "candidate_sha256")
                ):
                    raise DuplicateKey()
            json.loads(rec["record_counts"])
            s.receipts[rec["id"]] = rec
        elif sql == ap.SQL_SUPERSEDE:
            when, owner, gid = params
            g = s.generations.get(gid)
            if g and g["owner_id"] == owner and g["effective_marker"] == 1:
                g["effective_marker"] = None
                g["superseded_at"] = when
                self.rowcount = 1
        elif sql == ap.SQL_INSERT_GENERATION:
            rec = dict(zip(ap.GENERATION_COLUMNS, params))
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
        elif sql == ap.SQL_INSERT_ACTIVITY:
            rec = dict(zip(ap.ACTIVITY_COLUMNS, params))
            assert rec["id"] not in s.activities
            s.activities[rec["id"]] = rec
        elif sql == ap.SQL_INSERT_REVISION:
            rec = dict(zip(ap.REVISION_COLUMNS, params))
            assert rec["activity_id"] in s.activities  # FK
            assert rec["generation_id"] in s.generations  # FK
            for other in s.revisions.values():
                if (other["activity_id"], other["revision_no"]) == (
                    rec["activity_id"],
                    rec["revision_no"],
                ):
                    raise DuplicateKey()
            for name in ap.REVISION_AMOUNTS:
                assert (rec[f"{name}_state"] == "value") == (rec[name] is not None)
            s.revisions[rec["id"]] = rec
        elif sql == ap.SQL_INSERT_LINK:
            rec = dict(zip(ap.LINK_COLUMNS, params))
            assert rec["revision_id"] in s.revisions  # FK
            for other in s.links:
                if (other["source_key"], other["revision_id"]) == (
                    rec["source_key"],
                    rec["revision_id"],
                ):
                    raise DuplicateKey()
            s.links.append(rec)
        elif sql == ap.SQL_INSERT_LIFECYCLE:
            self._lifecycle(dict(zip(ap.LIFECYCLE_COLUMNS, params)))
        elif sql == ap.SQL_SET_EFFECTIVE:
            status, new_rev, owner, aid, old_rev = params
            a = s.activities.get(aid)
            if a and a["owner_id"] == owner and a["effective_revision_id"] == old_rev:
                a["status"] = status
                a["effective_revision_id"] = new_rev
                self.rowcount = 1
        elif sql == ap.SQL_INSERT_LINEAGE:
            s.lineage.append(dict(zip(ap.LINEAGE_COLUMNS, params)))
        elif sql == ap.SQL_INSERT_PRIVACY:
            rec = dict(zip(ap.PRIVACY_COLUMNS, params))
            for other in s.privacy:
                if (other["subject_table"], other["subject_ref"]) == (
                    rec["subject_table"],
                    rec["subject_ref"],
                ):
                    raise DuplicateKey()
            s.privacy.append(rec)
        else:  # pragma: no cover - a new statement needs a handler
            raise AssertionError("unexpected SQL")

    def _lifecycle(self, rec: dict[str, Any]) -> None:
        """Mimic the #1683 table: PK, FK and the publisher-row trigger checks."""
        s = self.s
        rev = s.revisions[rec["revision_id"]]  # FK
        if rec["revision_id"] in s.lifecycles:
            raise DuplicateKey()
        gen = s.generations[rev["generation_id"]]
        head = max(
            g["generation_no"]
            for g in s.generations.values()
            if (g["owner_id"], g["account_id"], g["resource"])
            == (gen["owner_id"], gen["account_id"], gen["resource"])
        )
        act = s.activities[rev["activity_id"]]
        status = "rejected" if rec["lifecycle"] == "cancelled" else "effective"
        if rec["lifecycle"] == "cancelled" and any(  # #1607 v2 trigger
            x["retiring_revision_id"] == rec["revision_id"] for x in s.supersessions
        ):
            status = "superseded"
        assert rec["recorded_by"] == "publisher"
        assert gen["generation_no"] == head, "not of the chain head"
        assert act["effective_revision_id"] == rec["revision_id"], "not effective"
        assert act["status"] == status, "contradicts the status"
        assert rec["lifecycle"] == "active" or rev["supersedes_revision_id"]
        s.lifecycles[rec["revision_id"]] = rec


class FakeConn:
    def __init__(self, database: str = "openbb_portfolio") -> None:
        self.database = database
        self.sql_mode = "STRICT_TRANS_TABLES,NO_ZERO_DATE"
        self.committed = State()
        self.work = self.committed
        self.in_txn = False
        self.log: list[str] = []
        self.fence_now = None
        self.autocommitted: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.isolation_set = 0
        self.fail_commit = False
        self.before: dict[str, Any] = {}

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
        *,
        outcome: str,
        discrepancy_class: str = "none",
        decided_by: str | None = None,
        policy: str | None = None,
        review: str | None = None,
    ) -> None:
        """Seed a decision; the outcome is always explicit (no silent accept).

        ``review`` is the ``owner_review_sha256`` (#1626): the batch hash the
        owner reviewed; ``None`` on automatic rows.
        """
        if decided_by is None:  # FS-027 records source cancellations itself
            cancel = discrepancy_class == "cancelled_at_source"
            decided_by = "auto_policy" if cancel else "owner"
        self.committed.decisions[(owner, decision)] = (
            outcome,
            ref,
            epoch,
            discrepancy_class,
            decided_by,
            (policy or DEFAULT_POLICY) if decided_by == "auto_policy" else None,
            review,
        )

    def counts(self) -> dict[str, int]:
        s = self.committed
        return {
            "receipts": len(s.receipts),
            "generations": len(s.generations),
            "activities": len(s.activities),
            "revisions": len(s.revisions),
            "links": len(s.links),
            "lifecycles": len(s.lifecycles),
            "supersessions": len(s.supersessions),
            "lineage": len(s.lineage),
            "privacy": len(s.privacy),
        }

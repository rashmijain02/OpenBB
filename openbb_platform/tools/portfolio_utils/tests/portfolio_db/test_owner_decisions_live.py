"""Opt-in live test: owner decisions written only by the owner path (#1571, #1618).

Runs the real migrations on a THROWAWAY MySQL 8.4 (the FS-028 ``world``
fixture), applies ``migrate_owner_decisions`` as ``pdp_migrator`` and its
emitted grants, then acts as users holding only one role each:
``pdp_reconciler``, ``pdp_owner_control``, ``pdp_owner_reviewer`` and
``pdp_publisher``. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306, scratch schemas and
users dropped afterwards)::

    docker run -d --rm --name pdp-smoke -p 127.0.0.1:34044:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34044' pytest -m integration \
        tests/portfolio_db/test_owner_decisions_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811,T201

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import pymysql
import pytest
from portfolio_utils.portfolio_db import migrate_owner_decisions as mo
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    owner_decisions as od,
    snapshots as sp,
)

from .test_activity_publisher_live import (
    cand as act_cand,
    row as act_row,
)
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _run_portfolio,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import (
    World,
    cand as snap_cand,
    pos as snap_pos,
    world,
)

pytestmark = pytest.mark.integration

ER_TABLEACCESS_DENIED = 1142
ER_COLUMNACCESS_DENIED = 1143
ER_SIGNAL = 1644

SQL_AUTO = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
    " policy_epoch) VALUES (%s,%s,%s,'snaptrade','none',%s,%s,NOW(6),1)"
)
# the reconciler's automatic row: it alone may name ``tolerance`` (#1645)
SQL_AUTO_TOL = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, tolerance, discrepancy_class, outcome, decided_by,"
    " decided_at, policy_epoch) VALUES"
    " (%s,%s,%s,'snaptrade','{\"quantity\": \"exact\"}','none',%s,%s,NOW(6),1)"
)
SQL_WITH_REVIEW = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
    " policy_epoch, owner_review_sha256) VALUES"
    " (%s,%s,%s,'snaptrade','none',%s,%s,NOW(6),1,%s)"
)


@dataclass
class Owned:
    w: World
    reconciler: tuple[str, str]
    control: tuple[str, str]
    reviewer: tuple[str, str]

    def conn(self, user: tuple[str, str]):
        c = _connect(self.w.s.cfg, self.w.s.core_db, *user)
        c.autocommit(False)
        return c

    def record(self, request: od.OwnerDecisionRequest) -> od.OwnerDecisionReport:
        conn = self.conn(self.reviewer)
        try:
            return od.record_owner_decision(
                conn, request, database=self.w.s.core_db, apply=True
            )
        finally:
            conn.close()

    def owner_rows(self) -> list[tuple]:
        return list(
            _exec(
                self.w.admin(),
                "SELECT candidate_ref, outcome, decided_by, owner_review_sha256"
                " FROM reconciliation_decisions WHERE decided_by='owner'",
            ).fetchall()
        )


@pytest.fixture
def owned(world: World) -> Iterator[Owned]:
    s = world.s
    admin = world.admin()

    def scoped(phase: str) -> list[str]:
        lines: list[str] = []
        assert mo.run([f"--emit-grants={phase}"], out=lines.append) == 0
        return _scoped("\n".join(lines), s.tag, "openbb_portfolio", s.core_db)

    for stmt in scoped("roles"):
        _exec(admin, stmt)
    for _ in range(2):  # the second run is a no-op (guards, version row)
        assert _run_portfolio(s, mo.MIGRATION) == 0
    for stmt in scoped("tables"):
        _exec(admin, stmt)
    users = {
        role: _user_for(admin, s.cfg, s.tag, role)
        for role in ("reconciler", "owner_control", "owner_reviewer")
    }
    s.users += [u[0] for u in users.values()]
    try:
        yield Owned(
            world, users["reconciler"], users["owner_control"], users["owner_reviewer"]
        )
    finally:
        _exec(admin, f"DROP ROLE IF EXISTS '{s.tag}_pdp_owner_reviewer'")
        admin.close()


def _snap_request(o: Owned, c: sp.SnapshotCandidate, action="approve"):
    return od.OwnerDecisionRequest(
        owner_id=o.w.owner,
        action=action,
        reviewed_sha256=c.candidate_sha256,
        source_kind=c.source_kind,
        candidate_epoch=c.policy_epoch,
        targets=(od.OwnerTarget(c.candidate_ref),),
    )


def _publish(o: Owned, c: sp.SnapshotCandidate, approval: str):
    conn = o.w.publisher()
    try:
        return sp.publish_snapshot(
            conn, c, approval_ref=approval, database=o.w.s.core_db
        )
    finally:
        conn.close()


def test_reconciler_cannot_write_an_owner_decision(owned: Owned):
    o, owner = owned, owned.w.owner
    ref = "snapshot:" + "1" * 64
    conn = o.conn(o.reconciler)
    conn.autocommit(True)
    try:
        # naming decided_by='owner' without the review column: trigger refuses
        _rejected(conn, SQL_AUTO, (_uid(), owner, ref, "accepted", "owner"), ER_SIGNAL)
        # supplying the review column: no column privilege
        _rejected(
            conn,
            SQL_WITH_REVIEW,
            (_uid(), owner, ref, "accepted", "owner", "a" * 64),
            ER_COLUMNACCESS_DENIED,
        )
        # never UPDATE or DELETE
        _rejected(
            conn,
            "UPDATE reconciliation_decisions SET decided_by='owner'",
            None,
            ER_TABLEACCESS_DENIED,
        )
        _rejected(
            conn, "DELETE FROM reconciliation_decisions", None, ER_TABLEACCESS_DENIED
        )
        # its own automatic (held) rows still work through the column grant
        _exec(conn, SQL_AUTO_TOL, (_uid(), owner, ref, "deferred", "auto_policy"))
    finally:
        conn.close()
    assert o.owner_rows() == []
    assert o.w.count("reconciliation_decisions") == 1


def test_owner_control_cannot_write_a_reviewed_owner_decision(owned: Owned):
    # it keeps a column INSERT for #1611 account-mapping rows only
    o = owned
    ref = "snapshot:" + "2" * 64
    conn = o.conn(o.control)
    conn.autocommit(True)
    try:
        _rejected(
            conn,
            SQL_WITH_REVIEW,
            (_uid(), o.w.owner, ref, "accepted", "owner", "a" * 64),
            ER_COLUMNACCESS_DENIED,
        )
        _rejected(
            conn, SQL_AUTO, (_uid(), o.w.owner, ref, "accepted", "owner"), ER_SIGNAL
        )
        _rejected(
            conn,
            "UPDATE reconciliation_decisions SET outcome='rejected'",
            None,
            ER_TABLEACCESS_DENIED,
        )
    finally:
        conn.close()
    assert o.w.count("reconciliation_decisions") == 0


@pytest.mark.parametrize("role", ["control", "reviewer"])
def test_owner_roles_cannot_write_a_deferred_auto_policy_row(owned: Owned, role):
    """#1645: a held automatic row would block auto-publish and never go away."""
    o = owned
    refs = ("snapshot:" + "6" * 64, "activity:" + "7" * 64)
    conn = o.conn(getattr(o, role))
    conn.autocommit(True)
    try:
        for ref in refs:
            # without the reconciler's tolerance column: trigger refuses
            msg = _rejected(
                conn,
                SQL_AUTO,
                (_uid(), o.w.owner, ref, "deferred", "auto_policy"),
                ER_SIGNAL,
            )
            assert "reconciler tolerance" in msg
            # naming it: no column privilege
            _rejected(
                conn,
                SQL_AUTO_TOL,
                (_uid(), o.w.owner, ref, "deferred", "auto_policy"),
                ER_COLUMNACCESS_DENIED,
            )
    finally:
        conn.close()
    assert o.w.count("reconciliation_decisions") == 0


def test_reconciler_deferred_rows_need_its_tolerance(owned: Owned):
    o, owner = owned, owned.w.owner
    ref = "activity:" + "8" * 64
    conn = o.conn(o.reconciler)
    conn.autocommit(True)
    try:
        msg = _rejected(
            conn, SQL_AUTO, (_uid(), owner, ref, "deferred", "auto_policy"), ER_SIGNAL
        )
        assert "reconciler tolerance" in msg
        _exec(conn, SQL_AUTO_TOL, (_uid(), owner, ref, "deferred", "auto_policy"))
    finally:
        conn.close()
    assert o.w.count("reconciliation_decisions") == 1
    # even the administrator cannot write an automatic row without it
    _rejected(
        o.w.admin(),
        SQL_AUTO,
        (_uid(), owner, ref, "deferred", "auto_policy"),
        ER_SIGNAL,
    )


def test_owner_approval_publishes_and_any_change_invalidates_it(owned: Owned):
    o, w = owned, owned.w
    a, b, _ = w.inst
    c = snap_cand(w, [snap_pos(a, "10", "1500.25"), snap_pos(b, "3", "300")])
    rep = o.record(_snap_request(o, c))
    assert rep.counts == {"inserted": 1, "existing": 0}
    assert o.owner_rows() == [
        (c.candidate_ref, "accepted", "owner", c.candidate_sha256)
    ]
    # resubmitting is idempotent
    assert o.record(_snap_request(o, c)).counts == {"inserted": 0, "existing": 1}
    approval = rep.decision_ids[c.candidate_ref]

    # a changed candidate (one value differs) is not covered by the approval
    changed = snap_cand(w, [snap_pos(a, "10", "1500.26"), snap_pos(b, "3", "300")])
    assert changed.candidate_ref != c.candidate_ref
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, changed, approval)
    assert info.value.code == "approval_mismatch"
    # a widened candidate (one more row) neither
    wider = snap_cand(
        w,
        [
            snap_pos(a, "10", "1500.25"),
            snap_pos(b, "3", "300"),
            snap_pos(w.inst[2], "1", "1"),
        ],
    )
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, wider, approval)
    assert info.value.code == "approval_mismatch"

    # the exact candidate publishes with the owner's approval
    res = _publish(o, c, approval)
    assert res.outcome == "published"

    # a policy change (consent scope widened) invalidates any further use
    _exec(
        w.admin(),
        "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
        " VALUES (%s, 2, NOW(6), 'consent')",
        (w.owner,),
    )
    later = snap_cand(
        w, [snap_pos(a, "11", "1600")], as_of=c.valid_as_of.replace(hour=23)
    )
    with pytest.raises(od.OwnerDecisionRefused) as refused:
        o.record(_snap_request(o, later))
    assert refused.value.code == "policy_epoch_changed"
    assert len(o.owner_rows()) == 1


def test_decisions_are_immutable_for_everyone(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "1", "10")])
    o.record(_snap_request(o, c))
    conn = o.conn(o.reviewer)
    conn.autocommit(True)
    try:
        _rejected(
            conn,
            "UPDATE reconciliation_decisions SET outcome='rejected'",
            None,
            ER_TABLEACCESS_DENIED,
        )
        _rejected(
            conn, "DELETE FROM reconciliation_decisions", None, ER_TABLEACCESS_DENIED
        )
        # the reviewer cannot dress an automatic row up with a review either
        _rejected(
            conn,
            SQL_WITH_REVIEW,
            (_uid(), w.owner, c.candidate_ref, "accepted", "auto_policy", "a" * 64),
            ER_SIGNAL,
        )
    finally:
        conn.close()
    # even the administrator cannot rewrite a decision (trigger)
    _rejected(
        w.admin(),
        "UPDATE reconciliation_decisions SET outcome='rejected'",
        None,
        ER_SIGNAL,
    )


def test_owner_hold_blocks_publication_and_later_approval(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "2", "20")])
    approval = o.record(_snap_request(o, c)).decision_ids[c.candidate_ref]
    o.record(_snap_request(o, c, "hold"))
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, c, approval)
    assert info.value.code == "approval_overridden"
    with pytest.raises(od.OwnerDecisionRefused) as refused:
        o.record(_snap_request(o, c))
    assert refused.value.code == "owner_hold_or_rejection"


def test_owner_approval_of_an_activity_batch_publishes(owned: Owned):
    o, w = owned, owned.w
    rows = [
        act_row(w, f"snaptrade:bind1:{w.account}:A", amount="-10"),
        act_row(w, f"snaptrade:bind1:{w.account}:B", amount="-20"),
    ]
    c = act_cand(w, rows, "batch:owner")
    rep = o.record(
        od.OwnerDecisionRequest(
            owner_id=w.owner,
            action="approve",
            reviewed_sha256=c.candidate_sha256,
            source_kind=c.source_kind,
            candidate_epoch=c.policy_epoch,
            targets=tuple(od.OwnerTarget(c.revision_ref(r)) for r in c.rows),
        )
    )
    assert rep.counts["inserted"] == 2
    approvals = {r.lineage_key: rep.decision_ids[c.revision_ref(r)] for r in c.rows}
    conn = w.publisher()
    try:
        res = ap.publish_activities(conn, c, approvals=approvals, database=w.s.core_db)
    finally:
        conn.close()
    assert res.counts["created"] == 2
    # a row added to the batch has no approval: the widened batch is refused
    wider = act_cand(
        w, [*rows, act_row(w, f"snaptrade:bind1:{w.account}:C", amount="-5")], "b:2"
    )
    conn = w.publisher()
    try:
        with pytest.raises(ap.PublishRefused):
            ap.publish_activities(
                conn, wider, approvals=approvals, database=w.s.core_db
            )
    finally:
        conn.close()


def test_read_state_as_the_reviewer(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "5", "50")])
    o.record(_snap_request(o, c, "reject"))
    conn = o.conn(o.reviewer)
    try:
        state = od.read_decision_state(
            conn, w.owner, [c.candidate_ref], database=w.s.core_db
        )
    finally:
        conn.close()
    assert state.epoch == 1
    assert [(d.outcome, d.decided_by) for d in state.rows[c.candidate_ref]] == [
        ("rejected", "owner")
    ]

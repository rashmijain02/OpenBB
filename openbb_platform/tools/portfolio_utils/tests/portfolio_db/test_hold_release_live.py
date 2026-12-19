"""Opt-in live test: the owner releases a hold for the same hash (#1626, option b).

Runs on the FS-028 ``world`` (which applies ``migrate_owner_decisions``,
``migrate_decision_immutability``, ``migrate_auto_decision_guard`` and
``migrate_hold_release`` as ``pdp_migrator``) plus the #1571 ``owned`` roles,
on a THROWAWAY MySQL 8.4. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_*``, loopback only, never port 3306, scratch schemas and users
dropped afterwards). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

import threading
import uuid

import pymysql
import pytest
from portfolio_utils.portfolio_db import migrate_hold_release as mh
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    owner_decisions as od,
    snapshots as sp,
)

from .test_activity_publisher_live import (
    cand as act_cand,
    row as act_row,
)
from .test_ddl_live_smoke import _exec, _offline, _rejected, applied, schemas, smoke
from .test_decision_immutability_live import _approve_batch, _publish_acts
from .test_owner_decisions_live import (
    ER_SIGNAL,
    ER_TABLEACCESS_DENIED,
    SQL_AUTO_TOL,
    SQL_WITH_REVIEW,
    Owned,
    _publish,
    _snap_request,
    owned,
)
from .test_snapshot_publisher_live import (
    World,
    cand as snap_cand,
    pos as snap_pos,
    world,
)

pytestmark = pytest.mark.integration


def _refs(w: World, ref: str) -> int:
    return int(
        _exec(
            w.admin(),
            "SELECT COUNT(*) FROM reconciliation_decisions WHERE candidate_ref = %s",
            (ref,),
        ).fetchone()[0]
    )


def test_outcome_enum_gains_released_and_the_trigger_exists(owned: Owned):
    w = owned.w
    col = _exec(
        w.admin(),
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA ="
        " DATABASE() AND TABLE_NAME = 'reconciliation_decisions'"
        " AND COLUMN_NAME = 'outcome'",
    ).fetchone()[0]
    assert col == "enum('accepted','rejected','deferred','released')"
    trg = _exec(
        w.admin(),
        "SELECT ACTION_TIMING, EVENT_MANIPULATION FROM information_schema.TRIGGERS"
        " WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s",
        (mh.RELEASE_TRIGGER,),
    ).fetchall()
    assert trg == (("BEFORE", "INSERT"),)


def test_snapshot_publishes_only_after_the_owner_releases_the_hold(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "7", "70")])
    approval = o.record(_snap_request(o, c)).decision_ids[c.candidate_ref]
    o.record(_snap_request(o, c, "hold"))
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, c, approval)
    assert info.value.code == "approval_overridden"
    rel = o.record(_snap_request(o, c, "release"))
    assert rel.outcome == "released" and rel.counts["inserted"] == 1
    # a release is never itself an approval
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, c, rel.decision_ids[c.candidate_ref])
    assert info.value.code == "approval_not_accepted"
    assert _publish(o, c, approval).generation_no == 1


def test_hold_again_after_a_release_holds_again(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "8", "80")])
    approval = o.record(_snap_request(o, c)).decision_ids[c.candidate_ref]
    o.record(_snap_request(o, c, "hold"))
    o.record(_snap_request(o, c, "release"))
    assert o.record(_snap_request(o, c, "hold")).counts["inserted"] == 1
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, c, approval)
    assert info.value.code == "approval_overridden"
    assert o.record(_snap_request(o, c, "release")).counts["inserted"] == 1
    assert _publish(o, c, approval).generation_no == 1


def test_activity_release_frees_only_the_reviewed_batch_hash(owned: Owned):
    o, w = owned, owned.w
    a = act_row(w, f"snaptrade:rel1:{w.account}:A", amount="-10")
    full = act_cand(w, [a], "batch:rel-full")
    approvals = _approve_batch(o, full)
    targets = (od.OwnerTarget(full.revision_ref(a)),)

    def req(action, sha):
        return od.OwnerDecisionRequest(
            owner_id=w.owner,
            action=action,
            reviewed_sha256=sha,
            source_kind=full.source_kind,
            candidate_epoch=full.policy_epoch,
            targets=targets,
        )

    o.record(req("hold", full.candidate_sha256))
    with pytest.raises(od.OwnerDecisionRefused) as info:
        o.record(req("release", "e" * 64))
    assert info.value.code == "release_hash_mismatch"
    with pytest.raises(ap.PublishRefused):
        _publish_acts(w, full, approvals)
    o.record(req("release", full.candidate_sha256))
    assert _publish_acts(w, full, approvals).counts["created"] == 1


def test_holds_of_two_hashes_both_released_free_the_activity(owned: Owned):
    """#1626 review: hold A, release A, hold B (unreleased A variant) -> B."""
    o, w = owned, owned.w
    a = act_row(w, f"snaptrade:rel2:{w.account}:A", amount="-11")
    full = act_cand(w, [a], "batch:rel-two")
    approvals = _approve_batch(o, full)
    targets = (od.OwnerTarget(full.revision_ref(a)),)
    other = "e" * 64

    def req(action, sha):
        return od.OwnerDecisionRequest(
            owner_id=w.owner,
            action=action,
            reviewed_sha256=sha,
            source_kind=full.source_kind,
            candidate_epoch=full.policy_epoch,
            targets=targets,
        )

    o.record(req("hold", other))
    o.record(req("hold", full.candidate_sha256))
    o.record(req("release", full.candidate_sha256))
    # A (other) is held and unreleased, B released: B is still blocked
    with pytest.raises(ap.PublishRefused) as info:
        _publish_acts(w, full, approvals)
    assert info.value.code == "approval_overridden"
    # releasing A as well frees B
    o.record(req("release", other))
    assert _publish_acts(w, full, approvals).counts["created"] == 1


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "READ COMMITTED"])
def test_racing_releases_cannot_outnumber_the_hold(owned: Owned, isolation: str):
    """#1626 review (low): two direct-SQL releases of one hold; one is refused.

    The second session waits on the first one's release and is then refused
    (the trigger's counts are ``FOR SHARE`` locking reads), at either level.
    """
    w = owned.w
    ref = "snapshot:" + ("6" if isolation == "REPEATABLE READ" else "5") * 64
    sha = "6" * 64
    admin = w.admin()
    admin.autocommit(True)
    _exec(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "deferred", "owner", sha),
    )
    first, second = w.admin(), w.admin()
    for conn in (first, second):
        _exec(conn, f"SET SESSION TRANSACTION ISOLATION LEVEL {isolation}")
        conn.autocommit(False)
    _exec(second, "SET SESSION innodb_lock_wait_timeout = 20")
    # the second session takes its read view before the first one releases
    _exec(
        second,
        "SELECT COUNT(*) FROM reconciliation_decisions WHERE candidate_ref = %s",
        (ref,),
    ).fetchall()
    release = (str(uuid.uuid4()), w.owner, ref, "released", "owner", sha)
    _exec(first, SQL_WITH_REVIEW, release)
    out: dict[str, int] = {}

    def race() -> None:
        try:
            _exec(
                second,
                SQL_WITH_REVIEW,
                (str(uuid.uuid4()), w.owner, ref, "released", "owner", sha),
            )
            second.commit()
            out["ok"] = 1
        except pymysql.MySQLError as exc:
            out["err"] = int(exc.args[0])
            second.rollback()

    t = threading.Thread(target=race)
    t.start()
    t.join(1.0)
    first.commit()
    t.join(30)
    first.close()
    second.close()
    assert "err" in out, "a second release of one hold was written"
    assert out["err"] in (ER_SIGNAL, 1213)
    rel = _exec(
        admin,
        "SELECT COUNT(*) FROM reconciliation_decisions"
        " WHERE candidate_ref = %s AND outcome = 'released'",
        (ref,),
    ).fetchone()[0]
    assert int(rel) == 1
    # so a later hold of that hash holds again
    _exec(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "deferred", "owner", sha),
    )
    rows = _exec(
        admin,
        "SELECT outcome, decided_by, owner_review_sha256 FROM"
        " reconciliation_decisions WHERE candidate_ref = %s",
        (ref,),
    ).fetchall()
    assert sp.owner_hold_blocks(rows, sha)


def test_database_refuses_a_release_without_a_matching_hold(owned: Owned):
    w = owned.w
    ref = "snapshot:" + "9" * 64
    sha = "9" * 64
    admin = w.admin()
    admin.autocommit(True)
    # no hold at all
    msg = _rejected(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "released", "owner", sha),
        ER_SIGNAL,
    )
    assert "unreleased owner hold" in msg
    _exec(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "deferred", "owner", sha),
    )
    # another hash
    msg = _rejected(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "released", "owner", "8" * 64),
        ER_SIGNAL,
    )
    assert "unreleased owner hold" in msg
    # the matching release goes in once; a second one is refused
    _exec(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "released", "owner", sha),
    )
    _rejected(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "released", "owner", sha),
        ER_SIGNAL,
    )
    assert _refs(w, ref) == 2
    # the release row is immutable like every decision
    _rejected(
        admin,
        "DELETE FROM reconciliation_decisions WHERE outcome = 'released'",
        None,
        ER_SIGNAL,
    )
    _rejected(
        admin,
        "UPDATE reconciliation_decisions SET outcome = 'deferred'"
        " WHERE outcome = 'released'",
        None,
        ER_SIGNAL,
    )
    assert _refs(w, ref) == 2


def test_auto_policy_can_never_write_a_release(owned: Owned):
    o, w = owned, owned.w
    ref = "snapshot:" + "7" * 64
    admin = w.admin()
    admin.autocommit(True)
    _exec(
        admin,
        SQL_WITH_REVIEW,
        (str(uuid.uuid4()), w.owner, ref, "deferred", "owner", "7" * 64),
    )
    # even the administrator cannot write an automatic release
    _rejected(
        admin,
        SQL_AUTO_TOL,
        (str(uuid.uuid4()), w.owner, ref, "released", "auto_policy"),
        ER_SIGNAL,
    )
    # nor can the reconciler's or owner control's own connection
    for user in (o.reconciler, o.control):
        conn = o.conn(user)
        conn.autocommit(True)
        try:
            _rejected(
                conn,
                (
                    SQL_AUTO_TOL
                    if user == o.reconciler
                    else SQL_AUTO_TOL.replace(" tolerance,", "").replace(
                        '\'{"quantity": "exact"}\',', ""
                    )
                ),
                (str(uuid.uuid4()), w.owner, ref, "released", "auto_policy"),
                None,
            )
        finally:
            conn.close()
    assert _refs(w, ref) == 1

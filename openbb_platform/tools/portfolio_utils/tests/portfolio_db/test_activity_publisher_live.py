"""Opt-in live test: FS-029 activity publisher on MySQL 8.4 (#1570).

Runs the real migrations on a THROWAWAY server (the FS-028 ``world`` fixture:
core, facts and publication as ``pdp_migrator``, the compat phase-2 grants, one
owner, account, three instruments and policy epoch 1), then publishes as a user
holding only the emitted ``pdp_publisher`` grants. Gated and guarded exactly like
``test_ddl_live_smoke.py`` (same ``PDP_DDL_SMOKE_*`` settings, loopback only,
never port 3306, unique scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-smoke -p 127.0.0.1:34022:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34022' pytest -m integration \
        tests/portfolio_db/test_activity_publisher_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pymysql
import pytest
from portfolio_utils.portfolio_db.publish import activities as ap
from portfolio_utils.portfolio_db.reconciliation import reconcile_activities
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .reconcile_helpers import act, table
from .test_ddl_live_smoke import _exec, _offline, _uid, applied, schemas, smoke
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
KEY_A = "snaptrade:bind1:acct1:aaaa"
KEY_B = "snaptrade:bind1:acct1:bbbb"
TABLES = (
    "activities",
    "activity_revisions",
    "activity_source_links",
    "ingest_receipts",
    "canonical_generations",
    "source_lineage",
    "privacy_classifications",
)


def val(x: str) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)


def row(w: World, key: str = KEY_A, amount="-1500.25", **kw):
    base = {
        "lineage_key": key,
        "activity_class": "buy",
        "trade_date": date(2026, 11, 30),
        "original_type": "BUY",
        "currency": "USD",
        "valid_as_of": T0,
        "instrument_id": w.inst[0],
        "units": val("0.000000000001"),
        "price": val("150.025"),
        "amount": val(amount),
        "fee": val("0"),
        "commission": NULL,
        "description": "synthetic",
    }
    base.update(kw)
    return ap.ActivityRevisionRow(**base)


def fix(prev, **kw):
    return replace(prev, supersedes_content_sha256=prev.content_sha256, **kw)


def cand(w: World, rows, ref="batch:live", epoch=1) -> ap.ActivityCandidate:
    return ap.ActivityCandidate(
        owner_id=w.owner,
        account_id=w.account,
        source_kind="snaptrade",
        valid_as_of=T0,
        observed_at=T0 + timedelta(minutes=1),
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref=ref,
        policy_epoch=epoch,
        rows=tuple(rows),
    )


AUTO_TOLERANCE = '{"quantity": "exact"}'


def approve(  # pylint: disable=too-many-arguments
    w: World,
    c: ap.ActivityCandidate,
    *,
    outcome: str,
    klass: str = "none",
    decided_by: str = "owner",
    policy: str | None = None,
) -> dict:
    """Insert one decision per row (explicit outcome); return the approval map."""
    out = {}
    for r in c.rows:
        did = _uid()
        _exec(
            w.admin(),
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, tolerance, discrepancy_class, outcome,"
            " decided_by, approval_policy_id, decided_at, policy_epoch,"
            " owner_review_sha256)"
            " VALUES (%s,%s,%s,'snaptrade',%s,%s,%s,%s,%s,NOW(6),%s,%s)",
            (
                did,
                w.owner,
                c.revision_ref(r),
                # an automatic row carries the reconciler's tolerance (#1645)
                AUTO_TOLERANCE if decided_by == "auto_policy" else None,
                klass,
                outcome,
                decided_by,
                policy,
                c.policy_epoch,
                # the owner reviewed this exact batch (#1626)
                c.candidate_sha256 if decided_by == "owner" else None,
            ),
        )
        out[r.lineage_key] = did
    return out


def publish(w: World, c: ap.ActivityCandidate, approvals=None, **kw):
    conn = w.publisher()
    try:
        approvals = (
            approve(w, c, outcome="accepted") if approvals is None else approvals
        )
        return ap.publish_activities(
            conn, c, approvals=approvals, database=w.s.core_db, **kw
        )
    finally:
        conn.close()


def counts(w: World) -> dict[str, int]:
    return {t: w.count(t) for t in TABLES}


def lineage(w: World, key: str = KEY_A) -> tuple[tuple, list[tuple]]:
    admin = w.admin()
    act = _exec(
        admin,
        "SELECT a.id, a.status, a.effective_revision_id FROM activities a JOIN"
        " activity_source_links l ON l.activity_id = a.id WHERE l.source_key=%s"
        " GROUP BY a.id, a.status, a.effective_revision_id",
        (key,),
    ).fetchall()
    assert len(act) == 1
    revs = _exec(
        admin,
        "SELECT id, revision_no, supersedes_revision_id, amount, amount_state,"
        " commission, commission_state, units, fx_rate_state, generation_id"
        " FROM activity_revisions WHERE activity_id=%s ORDER BY revision_no",
        (act[0][0],),
    ).fetchall()
    return act[0], list(revs)


def test_create_correct_cancel_reinstate_with_one_effective_revision(world: World):
    w = world
    r1 = row(w, amount="-123456789012.12345678")
    res1 = publish(w, cand(w, [r1, row(w, KEY_B, activity_class="dividend")]))
    assert res1.counts["created"] == 2
    act, revs = lineage(w)
    assert act[1] == "effective" and act[2] == revs[0][0]
    # exact decimals, VSTATE kept, null never zero
    assert revs[0][3] == Decimal("-123456789012.12345678") and revs[0][4] == "value"
    assert revs[0][5] is None and revs[0][6] == "null"
    assert revs[0][7] == Decimal("0.000000000001") and revs[0][8] == "absent"
    assert revs[0][9] == res1.generation_id

    r2 = fix(r1, amount=val("-1500.30"))
    res2 = publish(w, cand(w, [r2], "batch:2"))
    assert res2.counts == {
        "rows": 1,
        "created": 0,
        "corrected": 1,
        "cancelled": 0,
        "unchanged": 0,
    }
    act, revs = lineage(w)
    assert [r[1] for r in revs] == [1, 2] and revs[1][2] == revs[0][0]
    assert act[2] == revs[1][0] and act[1] == "effective"

    r3 = fix(r2, lifecycle="cancelled")
    publish(w, cand(w, [r3], "batch:3"))
    act, revs = lineage(w)
    assert act[1] == "rejected" and act[2] == revs[2][0] and len(revs) == 3

    r4 = fix(r3, lifecycle="active")
    publish(w, cand(w, [r4], "batch:4"))
    act, revs = lineage(w)
    assert act[1] == "effective" and act[2] == revs[3][0] and len(revs) == 4
    assert w.count("activities") == 2  # corrections never add an economic event

    # one effective checkpoint generation for the account's activities
    gens = _exec(
        w.admin(),
        "SELECT COUNT(*), SUM(effective_marker = 1) FROM canonical_generations"
        " WHERE account_id=%s AND resource='activities'",
        (w.account,),
    ).fetchone()
    assert gens[0] == 4 and gens[1] == 1

    # stale correction (names r1) is refused, nothing written
    before = counts(w)
    with pytest.raises(ap.PublishRefused) as info:
        publish(w, cand(w, [fix(r1, amount=val("-7"))], "batch:5"))
    assert info.value.code == "stale_correction"
    assert counts(w) == before


def test_held_decision_is_never_published(world: World):
    w = world
    c = cand(w, [row(w), row(w, KEY_B)])
    approvals = approve(w, c, outcome="accepted")
    held = approve(w, cand(w, [c.rows[1]]), outcome="deferred")
    approvals[KEY_B] = held[KEY_B]
    with pytest.raises(ap.PublishRefused) as info:
        publish(w, c, approvals=approvals)
    assert info.value.code == "approval_not_accepted"
    assert w.count("activities") == 0 and w.count("ingest_receipts") == 0


@pytest.mark.parametrize("stage", ap.FAULT_STAGES)
def test_crash_at_each_stage_rolls_back_on_innodb(world: World, stage: str):
    w = world
    r1 = row(w)
    publish(w, cand(w, [r1]))
    c = cand(w, [fix(r1, amount=val("-1")), row(w, KEY_B)], "batch:2")
    approvals = approve(w, c, outcome="accepted")
    before = counts(w)

    def fault(at: str) -> None:
        if at == stage:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError):
        publish(w, c, approvals=approvals, fault=fault)
    assert counts(w) == before
    act, revs = lineage(w)
    assert act[2] == revs[0][0] and len(revs) == 1
    res = publish(w, c, approvals=approvals)
    assert res.outcome == ap.OUTCOME_PUBLISHED
    assert publish(w, c, approvals=approvals).outcome == ap.OUTCOME_REPLAYED
    assert w.count("activity_revisions") == 3


@pytest.mark.parametrize("first", [True, False])
def test_concurrent_publishers_of_one_batch_publish_once(world: World, first: bool):
    """Two workers race on one batch: one publishes, the other replays."""
    w = world
    if not first:
        publish(w, cand(w, [row(w, "snaptrade:bind1:acct1:cccc")], "batch:0"))
    c = cand(w, [row(w)])
    approvals = approve(w, c, outcome="accepted")
    other: list[object] = []

    def run_other() -> None:
        try:
            other.append(publish(w, c, approvals=approvals))
        except (
            Exception
        ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            other.append(exc)

    thread = threading.Thread(target=run_other)

    def fault(at: str) -> None:
        if at == "locked" and thread.ident is None:  # once, not on a retry
            thread.start()
            time.sleep(1.0)  # let the other worker reach its lock wait

    mine = publish(w, c, approvals=approvals, fault=fault)
    thread.join(30)
    assert len(other) == 1 and isinstance(other[0], ap.ActivityPublishResult), other
    outcomes = sorted([mine.outcome, other[0].outcome])
    assert outcomes == sorted([ap.OUTCOME_PUBLISHED, ap.OUTCOME_REPLAYED])
    assert mine.receipt_id == other[0].receipt_id
    _act, revs = lineage(w)
    assert len(revs) == 1
    assert w.count("ingest_receipts") == (1 if first else 2)


def test_concurrent_corrections_of_one_lineage_apply_once(world: World):
    """Two different batches correct the same revision: one wins, one is stale."""
    w = world
    r1 = row(w)
    publish(w, cand(w, [r1]))
    ca = cand(w, [fix(r1, amount=val("-1"))], "batch:a")
    cb = cand(w, [fix(r1, amount=val("-2"))], "batch:b")
    appr_a, appr_b = approve(w, ca, outcome="accepted"), approve(
        w, cb, outcome="accepted"
    )
    other: list[object] = []

    def run_other() -> None:
        try:
            other.append(publish(w, cb, approvals=appr_b))
        except (
            Exception
        ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            other.append(exc)

    thread = threading.Thread(target=run_other)

    def fault(at: str) -> None:
        if at == "locked" and thread.ident is None:
            thread.start()
            time.sleep(1.0)

    mine = publish(w, ca, approvals=appr_a, fault=fault)
    thread.join(30)
    assert mine.counts["corrected"] == 1
    assert isinstance(other[0], ap.PublishRefused), other
    assert other[0].code == "stale_correction"
    act, revs = lineage(w)
    assert len(revs) == 2 and act[2] == revs[1][0]
    assert revs[1][3] == Decimal("-1")


def test_publisher_role_cannot_rewrite_or_delete_evidence(world: World):
    w = world
    publish(w, cand(w, [row(w)]))
    conn = w.publisher()
    for sql in (
        "DELETE FROM activities",
        "DELETE FROM activity_revisions",
        "DELETE FROM activity_source_links",
        "UPDATE activity_revisions SET amount = 0",
        "UPDATE activity_source_links SET link_state = 'candidate'",
        "UPDATE activities SET activity_class = 'sell'",
        "UPDATE activities SET trade_date = '2020-01-01'",
        "UPDATE reconciliation_decisions SET outcome = 'accepted'",
    ):
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(conn, sql)
        assert info.value.args[0] in (1142, 1143, 1644), sql
    conn.rollback()
    conn.close()


def test_fs027_cancellation_decision_publishes_end_to_end(world: World):
    """The engine's own decision for a source cancellation, persisted as is."""
    w = world
    ev = act("snaptrade", "id1", status="cancelled")
    (d,) = reconcile_activities([ev], table()).decisions
    assert (d.db_outcome, d.discrepancy_class) == ("rejected", "cancelled_at_source")
    policy = _uid()
    _exec(
        w.admin(),
        "INSERT INTO approval_policies (id, owner_id, resource, mode,"
        " effective_from, policy_epoch) VALUES"
        # a source cancellation needs its own opt-in mode (#1606)
        " (%s,%s,'activities','auto_source_cancellation',NOW(6),1)",
        (policy, w.owner),
    )
    r1 = row(w)
    publish(w, cand(w, [r1]))
    cancel = fix(r1, lifecycle="cancelled")
    c = cand(w, [cancel], "batch:2")
    approvals = approve(
        w,
        c,
        outcome=d.db_outcome,
        klass=d.discrepancy_class,
        decided_by=d.decided_by,
        policy=policy,
    )
    # the same decision never approves an active correction
    active = cand(w, [fix(r1, amount=val("-1"))], "batch:3")
    wrong = approve(
        w,
        active,
        outcome=d.db_outcome,
        klass=d.discrepancy_class,
        decided_by=d.decided_by,
        policy=policy,
    )
    with pytest.raises(ap.PublishRefused) as info:
        publish(w, active, approvals=wrong)
    assert info.value.code == "approval_not_accepted"
    res = publish(w, c, approvals=approvals)
    assert res.counts["cancelled"] == 1
    act_row, revs = lineage(w)
    assert act_row[1] == "rejected" and act_row[2] == revs[1][0] and len(revs) == 2

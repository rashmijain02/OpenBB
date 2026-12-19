"""FS-029 (#1570): activity publisher with correction lineage, offline unit tests.

The live behaviour (real InnoDB transactions, grants and locks) is in
``test_activity_publisher_live.py``. These tests drive the same code against an
in-memory store (``activity_fakes``) that dispatches on the publisher's named SQL
constants and honours begin/commit/rollback.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import ast
import copy
import inspect
import logging
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.reconciliation import reconcile_activities
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .activity_fakes import DEFAULT_POLICY, DuplicateKey, FakeConn
from .reconcile_helpers import act, table

OWNER = "0000000a-0000-4000-8000-000000000001"
ACCOUNT = "0000000b-0000-4000-8000-000000000002"
OTHER_ACCOUNT = "0000000b-0000-4000-8000-000000000009"
INST = "0000000c-0000-4000-8000-000000000003"
T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
CANARY = Decimal("987654.32109876")  # must never reach logs or exceptions
KEY_A = "snaptrade:bind1:acct1:aaaa"
KEY_B = "snaptrade:bind1:acct1:bbbb"
API_SOURCE = "snaptrade"


def val(x) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)


def row(key: str = KEY_A, amount="-1500.25", **kw) -> ap.ActivityRevisionRow:
    base = {
        "lineage_key": key,
        "activity_class": "buy",
        "trade_date": date(2026, 11, 30),
        "original_type": "BUY",
        "currency": "USD",
        "valid_as_of": T0,
        "instrument_id": INST,
        "units": val("10"),
        "price": val("150.025"),
        "amount": val(amount),
        "fee": val("0"),
        "commission": NULL,
        "description": "synthetic",
    }
    base.update(kw)
    return ap.ActivityRevisionRow(**base)


def cand(rows=None, epoch=1, **kw) -> ap.ActivityCandidate:
    base = {
        "owner_id": OWNER,
        "account_id": ACCOUNT,
        "source_kind": "snaptrade",
        "valid_as_of": T0,
        "observed_at": T0 + timedelta(minutes=5),
        "adapter_version": "snaptrade-adapter/1",
        "normalizer_version": "snaptrade-normalize/1",
        "source_ref": "batch:0001",
        "policy_epoch": epoch,
        "rows": tuple((row(),) if rows is None else rows),
    }
    base.update(kw)
    return ap.ActivityCandidate(**base)


def approve(
    conn: FakeConn, c: ap.ActivityCandidate, *, outcome: str, epoch=1, klass="none"
):
    """Seed one decision per row (explicit outcome); return the approval map."""
    out = {}
    for r in c.rows:
        did = str(uuid.uuid4())
        conn.seed_decision(
            OWNER,
            did,
            c.revision_ref(r),
            epoch,
            outcome=outcome,
            discrepancy_class=klass,
            # the owner reviewed this exact batch (#1626); FS-027 rows carry none
            review=None if klass == "cancelled_at_source" else c.candidate_sha256,
        )
        out[r.lineage_key] = did
    return out


@pytest.fixture
def conn() -> FakeConn:
    c = FakeConn()
    c.seed_epoch(OWNER, 1)
    return c


def publish(conn, c, **kw):
    if "approvals" not in kw:
        kw["approvals"] = approve(conn, c, outcome="accepted")
    return ap.publish_activities(conn, c, **kw)


def activity(conn: FakeConn, key: str = KEY_A) -> dict:
    links = [lk for lk in conn.committed.links if lk["source_key"] == key]
    ids = {lk["activity_id"] for lk in links}
    assert len(ids) == 1
    return conn.committed.activities[ids.pop()]


def revisions(conn: FakeConn, aid: str) -> list[dict]:
    revs = [r for r in conn.committed.revisions.values() if r["activity_id"] == aid]
    return sorted(revs, key=lambda r: r["revision_no"])


def correction(prev: ap.ActivityRevisionRow, **kw) -> ap.ActivityRevisionRow:
    return replace(prev, supersedes_content_sha256=prev.content_sha256, **kw)


# ---- identity ----------------------------------------------------------------


def test_batch_identity_ignores_observed_at_and_row_order():
    a, b = row(KEY_A), row(KEY_B)
    c1 = cand([a, b])
    c2 = cand([b, a], observed_at=T0 + timedelta(days=3))
    assert c1.candidate_sha256 == c2.candidate_sha256
    assert len(c1.candidate_sha256) == 64


def test_batch_identity_covers_account_source_adapter_and_rows():
    base = cand().candidate_sha256
    assert cand(account_id=OTHER_ACCOUNT).candidate_sha256 != base
    assert cand(adapter_version="snaptrade-adapter/2").candidate_sha256 != base
    assert cand(rows=[row(amount="-1500.26")]).candidate_sha256 != base


def test_revision_ref_names_content_lineage_and_predecessor():
    c = cand()
    r = row()
    ref = c.revision_ref(r)
    assert ref.startswith("activity:") and len(ref) == len("activity:") + 64
    assert c.revision_ref(row(amount="-1500.250")) == ref  # exact decimal value
    assert c.revision_ref(row(amount="-1500.26")) != ref
    assert c.revision_ref(row(key=KEY_B)) != ref
    assert c.revision_ref(correction(r)) != ref
    assert cand(account_id=OTHER_ACCOUNT).revision_ref(r) != ref
    assert c.revision_ref(replace(r, lifecycle="cancelled")) != ref


def test_revision_content_distinguishes_zero_null_absent():
    hashes = {
        row(fee=f).content_sha256
        for f in (
            val("0"),
            NULL,
            Amount(FieldState.ABSENT),
            Amount(FieldState.UNSUPPORTED),
        )
    }
    assert len(hashes) == 4


# ---- refusals before any SQL ------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"rows": ()}, "empty_candidate"),
        ({"source_kind": "csv_legacy"}, "unsupported_source_kind"),
        ({"observed_at": datetime(2026, 12, 1)}, "naive_timestamp"),
        ({"policy_epoch": True}, "invalid_epoch"),
        ({"rows": (row(staged=True),)}, "staged_record"),
        ({"rows": (row(review_flags=("sign_conflict_cash",)),)}, "flagged_record"),
        ({"rows": (row(activity_class="unclassified"),)}, "unclassified_activity"),
        ({"rows": (row(key="csv_import:abc"),)}, "lineage_source_mismatch"),
        ({"rows": (row(lifecycle="cancelled"),)}, "cancellation_without_predecessor"),
        ({"rows": (row(lifecycle="reversed"),)}, "invalid_enum"),
        ({"rows": (row(), row())}, "duplicate_lineage_key"),
        ({"rows": (row(amount="0.000000001"),)}, "scale_overflow"),
        ({"rows": (row(units=Amount(FieldState.VALUE, 1.5)),)}, "not_exact_decimal"),
        ({"rows": (row(fee=Amount(FieldState.NULL, Decimal(0))),)}, "state_mismatch"),
        ({"rows": (row(fx_rate=val("1.0000000000001")),)}, "scale_overflow"),
        ({"rows": (row(trade_at=T0),)}, "invalid_time_precision"),
        ({"rows": (row(time_precision="second"),)}, "invalid_time_precision"),
        ({"rows": (row(trade_date=T0),)}, "invalid_date"),
        ({"rows": (row(currency="usd"),)}, "invalid_currency"),
        ({"rows": (row(original_type=""),)}, "invalid_text"),
        ({"rows": (row(description="x" * 256),)}, "too_long"),
        ({"rows": (row(supersedes_content_sha256="zz"),)}, "invalid_hash"),
        ({"rows": (row(instrument_id="not-a-uuid"),)}, "invalid_id"),
    ],
)
def test_refusals_happen_before_any_sql(conn, change, code):
    c = cand(**change)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals={})
    assert info.value.code == code
    assert conn.log == []


def test_missing_approval_for_a_row_is_refused_before_any_sql(conn):
    c = cand([row(KEY_A), row(KEY_B)])
    approvals = approve(conn, c, outcome="accepted")
    del approvals[KEY_B]
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_missing"
    assert conn.log == []


def test_publisher_errors_share_the_snapshot_hierarchy():
    assert ap.PublishRefused is sp.PublishRefused
    assert ap.PublishFailed is sp.PublishFailed


# ---- first publish -------------------------------------------------------------


def test_first_publish_creates_one_effective_revision_per_activity(conn):
    c = cand([row(KEY_A), row(KEY_B, amount="250", activity_class="dividend")])
    approvals = approve(conn, c, outcome="accepted")
    res = ap.publish_activities(conn, c, approvals=approvals)
    assert res.outcome == ap.OUTCOME_PUBLISHED
    assert res.counts == {
        "rows": 2,
        "created": 2,
        "corrected": 0,
        "cancelled": 0,
        "unchanged": 0,
    }
    for key in (KEY_A, KEY_B):
        a = activity(conn, key)
        revs = revisions(conn, a["id"])
        assert a["status"] == "effective"
        assert a["effective_revision_id"] == revs[0]["id"]
        assert [r["revision_no"] for r in revs] == [1]
        assert revs[0]["supersedes_revision_id"] is None
        assert revs[0]["generation_id"] == res.generation_id
        link = [lk for lk in conn.committed.links if lk["source_key"] == key]
        assert len(link) == 1 and link[0]["link_state"] == "primary"
        assert link[0]["decision_id"] == approvals[key]
        assert link[0]["source_kind"] == "snaptrade"
    receipt = conn.committed.receipts[res.receipt_id]
    assert receipt["target"] == ap.RECEIPT_TARGET
    assert receipt["status"] == "committed" and receipt["approval_ref"] is None
    gens = list(conn.committed.generations.values())
    assert len(gens) == 1 and gens[0]["resource"] == "activities"
    assert gens[0]["effective_marker"] == 1 and gens[0]["snapshot_id"] is None
    assert gens[0]["receipt_id"] == res.receipt_id


def test_values_are_written_exactly_with_states(conn):
    publish(conn, cand([row(amount="-123456789012.12345678")]))
    rev = revisions(conn, activity(conn)["id"])[0]
    assert rev["amount"] == Decimal("-123456789012.12345678")
    assert rev["amount_state"] == "value"
    assert rev["fee"] == Decimal("0") and rev["fee_state"] == "value"
    assert rev["commission"] is None and rev["commission_state"] == "null"
    assert rev["accrued_interest"] is None
    assert rev["accrued_interest_state"] == "absent"
    assert rev["units"] == Decimal("10") and rev["price"] == Decimal("150.025")
    assert rev["original_type"] == "BUY" and rev["description"] == "synthetic"
    assert rev["content_sha256"] == row(amount="-123456789012.12345678").content_sha256


def test_lineage_and_privacy_default_to_no_model(conn):
    res = publish(conn, cand())
    a = activity(conn)
    rev = revisions(conn, a["id"])[0]
    lineage = conn.committed.lineage
    assert [(x["canonical_table"], x["canonical_ref"]) for x in lineage] == [
        ("activity_revisions", rev["id"])
    ]
    assert lineage[0]["receipt_id"] == res.receipt_id
    assert lineage[0]["normalizer_version"] == "snaptrade-normalize/1"
    subjects = {(p["subject_table"], p["subject_ref"]) for p in conn.committed.privacy}
    assert subjects == {("activities", a["id"]), ("activity_revisions", rev["id"])}
    assert {p["class"] for p in conn.committed.privacy} == {"private_no_model"}


def test_header_columns_pass_through(conn):
    r = row(
        trade_at=T0,
        time_precision="second",
        settle_date=date(2026, 12, 2),
        instrument_id=None,
    )
    publish(conn, cand([r]))
    a = activity(conn)
    assert a["trade_at"] == datetime(2026, 12, 1, 20, 0)  # UTC naive
    assert a["time_precision"] == "second"
    assert a["settle_date"] == date(2026, 12, 2)
    assert a["instrument_id"] is None
    assert a["activity_class"] == "buy" and a["trade_date"] == date(2026, 11, 30)


# ---- corrections and cancellations -------------------------------------------------


def test_correction_appends_a_revision_and_moves_the_effective_pointer(conn):
    r1 = row()
    first = publish(conn, cand([r1]))
    r2 = correction(r1, amount=val("-1500.30"), valid_as_of=T0 + timedelta(days=1))
    res = publish(conn, cand([r2], source_ref="batch:0002"))
    assert res.counts["corrected"] == 1 and res.counts["created"] == 0
    a = activity(conn)
    revs = revisions(conn, a["id"])
    assert [r["revision_no"] for r in revs] == [1, 2]
    assert revs[1]["supersedes_revision_id"] == revs[0]["id"]
    assert revs[1]["generation_id"] == res.generation_id
    assert revs[0]["amount"] == Decimal("-1500.25")  # evidence kept
    assert a["effective_revision_id"] == revs[1]["id"] and a["status"] == "effective"
    assert len(conn.committed.activities) == 1  # never a second economic event
    gens = conn.committed.generations
    assert gens[first.generation_id]["effective_marker"] is None
    assert gens[res.generation_id]["effective_marker"] == 1
    assert res.superseded_generation_id == first.generation_id


def test_cancellation_retires_the_activity_without_erasing_it(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    res = publish(conn, cand([cancel], source_ref="batch:0002"))
    assert res.counts["cancelled"] == 1
    a = activity(conn)
    revs = revisions(conn, a["id"])
    assert a["status"] == "rejected"  # no longer counted
    assert a["effective_revision_id"] == revs[1]["id"]
    assert revs[1]["content_sha256"] == cancel.content_sha256
    assert len(revs) == 2  # nothing erased


def test_reinstatement_after_cancellation_is_a_correction(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    publish(conn, cand([cancel], source_ref="b2"))
    back = correction(cancel, lifecycle="active")
    res = publish(conn, cand([back], source_ref="b3"))
    assert res.counts["corrected"] == 1
    a = activity(conn)
    assert a["status"] == "effective"
    assert [r["revision_no"] for r in revisions(conn, a["id"])] == [1, 2, 3]


def test_stale_correction_is_refused_and_writes_nothing(conn):
    r1 = row()
    publish(conn, cand([r1]))
    r2 = correction(r1, amount=val("-1"))
    publish(conn, cand([r2], source_ref="b2"))
    before = conn.counts()
    late = correction(r1, amount=val("-2"))  # names r1, but r2 is effective now
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([late], source_ref="b3"))
    assert info.value.code == "stale_correction"
    assert conn.counts() == before
    assert (
        activity(conn)["effective_revision_id"]
        == revisions(conn, activity(conn)["id"])[1]["id"]
    )


def test_correction_of_an_unknown_lineage_is_refused(conn):
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([correction(row())]))
    assert info.value.code == "predecessor_not_found"
    assert conn.counts()["activities"] == 0


def test_new_row_for_an_existing_lineage_with_changed_content_is_refused(conn):
    publish(conn, cand([row()]))
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([row(amount="-9")], source_ref="b2"))
    assert info.value.code == "stale_correction"


def test_header_change_is_refused_not_rewritten(conn):
    # #1607: an undeclared header change is refused; a declared one supersedes
    # (test_activity_supersession_1607.py), the header is never rewritten
    r1 = row()
    publish(conn, cand([r1]))
    moved = correction(r1, trade_date=date(2026, 11, 29))
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([moved], source_ref="b2"))
    assert info.value.code == "header_change_undeclared"
    assert len(conn.committed.revisions) == 1


def test_unchanged_row_in_a_later_batch_writes_no_revision(conn):
    publish(conn, cand([row(KEY_A)]))
    res = publish(conn, cand([row(KEY_A), row(KEY_B)], source_ref="b2"))
    assert res.counts["unchanged"] == 1 and res.counts["created"] == 1
    assert len(conn.committed.revisions) == 2
    assert len(conn.committed.activities) == 2


def test_lineage_bound_to_another_account_is_refused(conn):
    publish(conn, cand([row()]))
    conn.seed_epoch(OWNER, 1)
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([row()], account_id=OTHER_ACCOUNT))
    assert info.value.code == "lineage_account_mismatch"


@pytest.mark.parametrize("status", ["staged", "superseded"])
def test_lineage_not_owned_by_the_publisher_is_refused(conn, status):
    publish(conn, cand([row()]))
    activity(conn)["status"] = status
    r2 = correction(row(), amount=val("-1"))
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([r2], source_ref="b2"))
    assert info.value.code == "lineage_not_publishable"


def test_effective_pointer_moved_under_us_fails_and_rolls_back(conn):
    r1 = row()
    publish(conn, cand([r1]))

    def move() -> None:
        conn.work.activities[activity(conn)["id"]]["effective_revision_id"] = "x"

    conn.before[ap.SQL_SET_EFFECTIVE] = move
    before = conn.counts()
    with pytest.raises(ap.PublishFailed) as info:
        publish(conn, cand([correction(r1, amount=val("-1"))], source_ref="b2"))
    assert str(info.value) == "effective_revision_moved"
    assert conn.counts() == before


# ---- approvals, holds and policy epoch ------------------------------------------------


@pytest.mark.parametrize("outcome", ["deferred", "rejected"])
def test_held_or_rejected_rows_are_never_published(conn, outcome):
    c = cand([row(KEY_A), row(KEY_B)])
    approvals = approve(conn, c, outcome="accepted")
    held = approvals[KEY_B]
    conn.seed_decision(OWNER, held, c.revision_ref(c.rows[1]), 1, outcome=outcome)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_not_accepted"
    assert conn.counts()["activities"] == 0 and conn.counts()["receipts"] == 0


def test_subset_of_a_reviewed_batch_cannot_publish_alone(conn):
    """#1626: per-row owner approvals bind to the batch hash the owner reviewed."""
    full = cand([row(KEY_A), row(KEY_B)])
    approvals = approve(conn, full, outcome="accepted")
    subset = cand([full.rows[0]])  # same revision ref, other batch hash
    assert subset.revision_ref(subset.rows[0]) == full.revision_ref(full.rows[0])
    assert subset.candidate_sha256 != full.candidate_sha256
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, subset, approvals={KEY_A: approvals[KEY_A]})
    assert info.value.code == "approval_hash_mismatch"
    assert conn.counts()["activities"] == 0 and conn.counts()["receipts"] == 0
    # the reviewed batch itself publishes
    assert ap.publish_activities(conn, full, approvals=approvals).outcome


@pytest.mark.parametrize("review", [None, "0" * 64])
def test_owner_approval_without_the_batch_hash_is_refused(conn, review):
    c = cand([row(KEY_A)])
    did = str(uuid.uuid4())
    conn.seed_decision(
        OWNER, did, c.revision_ref(c.rows[0]), 1, outcome="accepted", review=review
    )
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals={KEY_A: did})
    assert info.value.code == "approval_hash_mismatch"
    assert conn.counts()["receipts"] == 0


def test_auto_policy_approval_needs_no_owner_review(conn):
    c = cand([row(KEY_A)])
    did = str(uuid.uuid4())
    conn.seed_decision(
        OWNER,
        did,
        c.revision_ref(c.rows[0]),
        1,
        outcome="accepted",
        decided_by="auto_policy",
    )
    out = ap.publish_activities(conn, c, approvals={KEY_A: did})
    assert out.counts["rows"] == 1


def test_owner_review_is_read_with_a_locking_read():
    assert ap.SQL_OWNER_REVIEW.endswith("FOR SHARE")
    assert "owner_review_sha256" in ap.SQL_OWNER_REVIEW


def test_approval_of_the_old_revision_cannot_publish_a_correction(conn):
    r1 = row()
    c1 = cand([r1])
    old = approve(conn, c1, outcome="accepted")
    ap.publish_activities(conn, c1, approvals=old)
    r2 = correction(r1, amount=val("-1"))
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, cand([r2], source_ref="b2"), approvals=old)
    assert info.value.code == "approval_mismatch"
    assert len(conn.committed.revisions) == 1


def test_unknown_decision_id_is_refused(conn):
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, cand(), approvals={KEY_A: str(uuid.uuid4())})
    assert info.value.code == "approval_missing"


def test_policy_epoch_changed_is_refused_inside_the_transaction(conn):
    c = cand()
    approvals = approve(conn, c, outcome="accepted")
    conn.seed_epoch(OWNER, 2)  # pause / revoke after approval
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "policy_epoch_changed"
    assert conn.counts()["receipts"] == 0


def test_stale_candidate_epoch_with_fresh_approval_is_refused(conn):
    conn.seed_epoch(OWNER, 2)
    c = cand(epoch=1)
    approvals = approve(conn, c, outcome="accepted", epoch=2)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "policy_epoch_changed"
    assert conn.counts()["receipts"] == 0


def test_stale_approval_epoch_is_refused(conn):
    conn.seed_epoch(OWNER, 2)
    c = cand(epoch=2)
    approvals = approve(conn, c, outcome="accepted", epoch=1)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "policy_epoch_changed"


def test_no_policy_epoch_is_refused():
    conn = FakeConn()
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand())
    assert info.value.code == "no_policy_epoch"


# ---- exactly once ------------------------------------------------------------------


def test_replay_ten_times_publishes_once(conn):
    c = cand([row(KEY_A), row(KEY_B)])
    approvals = approve(conn, c, outcome="accepted")
    first = ap.publish_activities(conn, c, approvals=approvals)
    for _ in range(10):
        again = ap.publish_activities(conn, c, approvals=approvals)
        assert again.outcome == ap.OUTCOME_REPLAYED
        assert again.receipt_id == first.receipt_id
        assert again.generation_id == first.generation_id
        assert again.counts == first.counts
    assert conn.counts()["revisions"] == 2 and conn.counts()["receipts"] == 1


def test_replay_after_epoch_change_still_reports_published(conn):
    c = cand()
    approvals = approve(conn, c, outcome="accepted")
    ap.publish_activities(conn, c, approvals=approvals)
    conn.seed_epoch(OWNER, 2)
    again = ap.publish_activities(conn, c, approvals=approvals)
    assert again.outcome == ap.OUTCOME_REPLAYED


@pytest.mark.parametrize("stage", ap.FAULT_STAGES)
def test_crash_at_any_stage_leaves_nothing_and_retry_is_exactly_once(conn, stage):
    r1 = row(KEY_A)
    publish(conn, cand([r1]))
    c = cand(
        [correction(r1, amount=val("-1")), row(KEY_B)],
        source_ref="b2",
        valid_as_of=T0 + timedelta(days=1),
    )
    approvals = approve(conn, c, outcome="accepted")
    before = conn.counts()
    seen: list[str] = []

    def fault(at: str) -> None:
        seen.append(at)
        if at == stage:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError):
        ap.publish_activities(conn, c, approvals=approvals, fault=fault)
    assert stage in seen
    assert conn.counts() == before
    assert (
        activity(conn, KEY_A)["effective_revision_id"]
        == revisions(conn, activity(conn, KEY_A)["id"])[0]["id"]
    )
    res = ap.publish_activities(conn, c, approvals=approvals)
    assert res.outcome == ap.OUTCOME_PUBLISHED
    assert res.counts["corrected"] == 1 and res.counts["created"] == 1
    again = ap.publish_activities(conn, c, approvals=approvals)
    assert again.outcome == ap.OUTCOME_REPLAYED
    assert conn.counts()["revisions"] == 3 and conn.counts()["generations"] == 2


def test_lost_commit_ack_is_rolled_back_and_retry_succeeds(conn):
    c = cand()
    approvals = approve(conn, c, outcome="accepted")
    conn.fail_commit = True
    with pytest.raises(ConnectionError):
        ap.publish_activities(conn, c, approvals=approvals)
    assert conn.counts()["receipts"] == 0
    conn.fail_commit = False
    assert ap.publish_activities(conn, c, approvals=approvals).outcome == (
        ap.OUTCOME_PUBLISHED
    )


def test_concurrent_duplicate_receipt_resolves_to_replay(conn):
    """A racing worker committed the same candidate between our read and insert."""
    c = cand()
    approvals = approve(conn, c, outcome="accepted")
    other = FakeConn()
    other.committed = conn.committed
    fired = []

    def race() -> None:
        if fired:
            return
        fired.append(1)
        other.committed = conn.committed
        ap.publish_activities(other, c, approvals=approvals)
        conn.committed = other.committed
        # InnoDB's unique check sees the other worker's committed receipt
        conn.work.receipts.update(copy.deepcopy(other.committed.receipts))

    conn.before[ap.SQL_INSERT_RECEIPT] = race
    res = ap.publish_activities(conn, c, approvals=approvals)
    assert res.outcome == ap.OUTCOME_REPLAYED
    assert conn.counts()["activities"] == 1 and conn.counts()["receipts"] == 1


def test_duplicate_key_without_receipt_retries(conn):
    """A different batch won the first generation row: retry, not failure."""
    c = cand()
    approvals = approve(conn, c, outcome="accepted")
    calls = []

    def clash() -> None:
        if not calls:
            calls.append(1)
            raise DuplicateKey()

    conn.before[ap.SQL_INSERT_GENERATION] = clash
    res = ap.publish_activities(conn, c, approvals=approvals)
    assert res.outcome == ap.OUTCOME_PUBLISHED and calls == [1]
    assert conn.counts()["generations"] == 1


# ---- transaction shape ---------------------------------------------------------------


def test_lock_order_and_locking_reads():
    assert ap.SQL_LOCK_CHAIN.endswith("FOR UPDATE")
    assert ap.SQL_LOCK_ACTIVITY.endswith("FOR UPDATE")
    for sql in (ap.SQL_RECEIPT, ap.SQL_EPOCHS, ap.SQL_APPROVAL, ap.SQL_LINEAGE_LINKS):
        assert sql.endswith("FOR SHARE")
    assert ap.SQL_REVISIONS.endswith("FOR SHARE")


def test_statement_order_in_one_transaction(conn):
    r1 = row()
    publish(conn, cand([r1]))
    conn.log.clear()
    publish(conn, cand([correction(r1, amount=val("-1"))], source_ref="b2"))
    log = conn.log
    begin = log.index("BEGIN")
    body = log[begin:]
    assert body[1] == ap.SQL_LOCK_CHAIN
    assert body[-1] == "COMMIT" and body.count("COMMIT") == 1
    order = [
        ap.SQL_RECEIPT,
        ap.SQL_EPOCHS,
        ap.SQL_APPROVAL,
        ap.SQL_LINEAGE_LINKS,
        ap.SQL_LOCK_ACTIVITY,
        ap.SQL_INSERT_RECEIPT,
        ap.SQL_SUPERSEDE,
        ap.SQL_INSERT_GENERATION,
        ap.SQL_INSERT_REVISION,
        ap.SQL_INSERT_LINK,
        ap.SQL_SET_EFFECTIVE,
        ap.SQL_INSERT_LINEAGE,
        ap.SQL_INSERT_PRIVACY,
    ]
    idx = [body.index(s) for s in order]
    assert idx == sorted(idx)
    assert ap.SQL_INSERT_ACTIVITY not in body  # a correction never adds an event
    assert conn.autocommitted == []


def test_refuses_non_portfolio_database():
    conn = FakeConn(database="openbb_fmp_cache_test")
    conn.seed_epoch(OWNER, 1)
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand(), database="openbb_fmp_cache_test")
    assert info.value.code == "refused_database"


def test_refuses_non_strict_session(conn):
    conn.sql_mode = "NO_ZERO_DATE"
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand())
    assert info.value.code == "non_strict_session"


def test_connect_is_the_snapshot_publisher_connection():
    assert ap.connect_publisher is sp.connect_publisher


# ---- privacy -------------------------------------------------------------------------


def test_no_financial_values_in_logs_reprs_or_errors(conn, caplog):
    r = row(amount=str(-CANARY), description="SECRET-DESC")
    c = cand([r])
    text = repr(c) + repr(r) + str(c)
    with caplog.at_level(logging.DEBUG, logger=ap.__name__):
        res = publish(conn, c)
        with pytest.raises(ap.PublishRefused) as info:
            publish(conn, cand([correction(r, trade_date=date(2020, 1, 1))]))
    text += caplog.text + str(info.value) + repr(res)
    assert "2026, 11, 30" not in repr(r) and INST not in repr(r)
    for secret in (str(CANARY), "SECRET-DESC", KEY_A, "aaaa"):
        assert secret not in text
    assert "published" in caplog.text


def test_no_float_or_round_in_publisher_source():
    tree = ast.parse(inspect.getsource(ap))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {"float", "round"} & names
    assert not {"quantize", "to_integral_value"} & attrs


def test_checkpoint_as_of_never_moves_backwards(conn):
    newer = publish(conn, cand([row(KEY_A)], valid_as_of=T0 + timedelta(days=2)))
    older = publish(conn, cand([row(KEY_B)], source_ref="b2"))
    gens = conn.committed.generations
    assert gens[newer.generation_id]["valid_as_of"] == datetime(2026, 12, 3, 20, 0)
    assert gens[older.generation_id]["effective_marker"] == 1
    assert gens[older.generation_id]["valid_as_of"] == datetime(2026, 12, 3, 20, 0)


# ---- FS-027 cancellation decisions ---------------------------------------------------


def _engine_cancellation():
    """Return the real FS-027 decision for a source-cancelled API activity."""
    a = act(API_SOURCE, "id1", status="cancelled")
    res = reconcile_activities([a], table())
    (d,) = [x for x in res.decisions if a.evidence_id in x.candidate_ref]
    assert (d.db_outcome, d.discrepancy_class, d.decided_by) == (
        "rejected",
        "cancelled_at_source",
        "auto_policy",
    )
    return d


def _seed_engine(conn, c, r, d) -> dict:
    did = str(uuid.uuid4())
    conn.seed_decision(
        OWNER,
        did,
        c.revision_ref(r),
        1,
        outcome=d.db_outcome,
        discrepancy_class=d.discrepancy_class,
    )
    return {r.lineage_key: did}


def test_fs027_cancellation_decision_publishes_the_cancellation(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    c = cand([cancel], source_ref="b2")
    res = ap.publish_activities(
        conn, c, approvals=_seed_engine(conn, c, cancel, _engine_cancellation())
    )
    assert res.counts["cancelled"] == 1
    a = activity(conn)
    assert a["status"] == "rejected"
    assert a["effective_revision_id"] == revisions(conn, a["id"])[1]["id"]


def test_fs027_cancellation_decision_never_approves_an_active_revision(conn):
    r1 = row()
    publish(conn, cand([r1]))
    active = correction(r1, amount=val("-1"))
    c = cand([active], source_ref="b2")
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(
            conn, c, approvals=_seed_engine(conn, c, active, _engine_cancellation())
        )
    assert info.value.code == "approval_not_accepted"
    assert len(conn.committed.revisions) == 1


@pytest.mark.parametrize(
    ("lifecycle", "outcome", "klass"),
    [
        ("cancelled", "rejected", "owner_rejected"),
        ("cancelled", "rejected", "none"),
        ("cancelled", "deferred", "cancelled_at_source"),
        ("active", "rejected", "cancelled_at_source"),
        ("active", "accepted", "cancelled_at_source"),
    ],
)
def test_other_rejections_and_mismatched_cancellations_are_refused(
    conn, lifecycle, outcome, klass
):
    r1 = row()
    publish(conn, cand([r1]))
    r2 = correction(r1, lifecycle=lifecycle, amount=val("-1"))
    c = cand([r2], source_ref="b2")
    approvals = approve(conn, c, outcome=outcome, klass=klass)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_not_accepted"
    assert len(conn.committed.revisions) == 1


def test_owner_accepted_cancellation_still_publishes(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    c = cand([cancel], source_ref="b2")
    approvals = approve(conn, c, outcome="accepted")
    assert ap.publish_activities(conn, c, approvals=approvals).counts["cancelled"] == 1


# ---- a later hold or rejection of the same ref wins (#1606) -----------------------


@pytest.mark.parametrize(
    ("outcome", "klass", "by"),
    [
        ("rejected", "owner_rejected", "owner"),
        ("deferred", "owner_review", "owner"),
        ("deferred", "approval_required", "auto_policy"),
    ],
)
def test_hold_or_rejection_recorded_after_the_approval_wins(conn, outcome, klass, by):
    r1 = row()
    c = cand([r1])
    engine_ok = str(uuid.uuid4())  # an automatic (persisted engine) acceptance
    conn.seed_decision(
        OWNER,
        engine_ok,
        c.revision_ref(r1),
        1,
        outcome="accepted",
        decided_by="auto_policy",
    )
    approvals = {r1.lineage_key: engine_ok}
    conn.seed_decision(
        OWNER,
        str(uuid.uuid4()),
        c.revision_ref(r1),
        1,
        outcome=outcome,
        discrepancy_class=klass,
        decided_by=by,
    )
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_overridden"
    assert conn.committed.revisions == [] or len(conn.committed.revisions) == 0


def test_owner_rejection_wins_over_the_engine_cancellation_record(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    c = cand([cancel], source_ref="b2")
    approvals = _seed_engine(conn, c, cancel, _engine_cancellation())
    conn.seed_decision(
        OWNER,
        str(uuid.uuid4()),
        c.revision_ref(cancel),
        1,
        outcome="rejected",
        discrepancy_class="cancelled_at_source",
        decided_by="owner",
    )
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_overridden"
    assert len(conn.committed.revisions) == 1


def test_owner_acceptance_of_a_cancelled_revision_still_publishes_with_the_record(
    conn,
):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    c = cand([cancel], source_ref="b2")
    _seed_engine(conn, c, cancel, _engine_cancellation())
    approvals = approve(conn, c, outcome="accepted")
    assert ap.publish_activities(conn, c, approvals=approvals).counts["cancelled"] == 1


def test_owner_acceptance_releases_an_automatic_hold(conn):
    r1 = row()
    c = cand([r1])
    conn.seed_decision(
        OWNER,
        str(uuid.uuid4()),
        c.revision_ref(r1),
        1,
        outcome="deferred",
        discrepancy_class="approval_required",
        decided_by="auto_policy",
    )
    approvals = approve(conn, c, outcome="accepted")  # the owner's acceptance
    assert ap.publish_activities(conn, c, approvals=approvals).counts["created"] == 1


# ---- #1578 F2: a paused or revoked auto policy stops persisted approvals -------


def test_automatic_approval_needs_its_policy_still_open(conn):
    r1 = row()
    c = cand([r1])
    ref = str(uuid.uuid4())
    conn.seed_decision(
        OWNER,
        ref,
        c.revision_ref(r1),
        1,
        outcome="accepted",
        decided_by="auto_policy",
        policy="p1",
    )
    conn.committed.policies["p1"] = datetime(2026, 12, 17, 12)  # paused
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals={r1.lineage_key: ref})
    assert info.value.code == "approval_policy_ended"
    assert conn.committed.revisions == [] or len(conn.committed.revisions) == 0
    conn.committed.policies["p1"] = None  # still open: publishes
    out = ap.publish_activities(conn, c, approvals={r1.lineage_key: ref})
    assert out.counts["created"] == 1


def test_cancellation_policy_ended_refuses_the_cancellation(conn):
    r1 = row()
    publish(conn, cand([r1]))
    cancel = correction(r1, lifecycle="cancelled")
    c = cand([cancel], source_ref="b2")
    approvals = _seed_engine(conn, c, cancel, _engine_cancellation())
    conn.committed.policies[DEFAULT_POLICY] = datetime(2026, 12, 17, 12)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_policy_ended"
    assert len(conn.committed.revisions) == 1


def test_policy_check_shares_the_snapshot_publisher_statements():
    assert ap.SQL_DECISION_POLICY is sp.SQL_DECISION_POLICY
    assert ap.SQL_POLICY_OPEN is sp.SQL_POLICY_OPEN

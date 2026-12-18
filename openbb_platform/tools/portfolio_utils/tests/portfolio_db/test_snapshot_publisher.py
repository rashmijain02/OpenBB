"""FS-028 (#1569): atomic snapshot-generation publisher, offline unit tests.

The live behaviour (real InnoDB transactions, triggers, grants and locks) is in
``test_snapshot_publisher_live.py``. These tests drive the same code against an
in-memory store (``snapshot_fakes``) that dispatches on the publisher's named SQL
constants and honours begin/commit/rollback.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import ast
import inspect
import logging
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .snapshot_fakes import FakeConn

OWNER = "0000000a-0000-4000-8000-000000000001"
ACCOUNT = "0000000b-0000-4000-8000-000000000002"
INST_A = "0000000c-0000-4000-8000-000000000003"
INST_B = "0000000c-0000-4000-8000-000000000004"
T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
CANARY = Decimal("987654.32109876")  # must never reach logs or exceptions


def val(x: str | Decimal) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)
ABSENT = Amount(FieldState.ABSENT)


def _amt(x) -> Amount:
    return x if isinstance(x, Amount) else val(x)


def pos(inst: str = INST_A, units="10", mv="1500.25", **kw) -> sp.PositionRow:
    base = {
        "instrument_id": inst,
        "position_discriminator": "",
        "currency": "USD",
        "units": _amt(units),
        "price": val("150.025"),
        "market_value": _amt(mv),
        "cost_basis_total": NULL,
        "cost_basis_per_unit": val("120.5"),
    }
    base.update(kw)
    return sp.PositionRow(**base)


def cand(
    positions=None, as_of=T0, observed=None, epoch=1, completeness=None, **kw
) -> sp.SnapshotCandidate:
    positions = (pos(),) if positions is None else tuple(positions)
    if completeness is None:
        completeness = "complete" if positions else "complete_empty"
    base = {
        "owner_id": OWNER,
        "account_id": ACCOUNT,
        "resource": "positions",
        "source_kind": "snaptrade",
        "valid_as_of": as_of,
        "observed_at": observed or as_of + timedelta(minutes=5),
        "completeness": completeness,
        "adapter_version": "snaptrade-adapter/1",
        "normalizer_version": "snaptrade-normalize/1",
        "source_ref": "batch:0001",
        "policy_epoch": epoch,
        "positions": positions,
    }
    base.update(kw)
    return sp.SnapshotCandidate(**base)


def approve(conn: FakeConn, c: sp.SnapshotCandidate, epoch=1, outcome="accepted"):
    did = str(uuid.uuid4())
    conn.seed_decision(OWNER, did, c.candidate_ref, epoch, outcome)
    return did


@pytest.fixture
def conn() -> FakeConn:
    c = FakeConn()
    c.seed_epoch(OWNER, 1)
    return c


def publish(conn, c, **kw):
    kw.setdefault("approval_ref", approve(conn, c))
    return sp.publish_snapshot(conn, c, **kw)


# ---- owner review binding (#1626) ----------------------------------------------


@pytest.mark.parametrize("review", [None, "0" * 64])
def test_owner_approval_must_carry_the_candidate_hash(conn, review):
    c = cand()
    did = approve(conn, c)
    conn.review[did] = review
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "approval_hash_mismatch"
    assert not conn.committed.receipts


def test_owner_approval_with_the_reviewed_hash_publishes(conn):
    c = cand()
    did = approve(conn, c)
    conn.review[did] = c.candidate_sha256
    assert sp.publish_snapshot(conn, c, approval_ref=did).generation_no == 1


# ---- candidate identity ------------------------------------------------------


def test_identity_covers_account_resource_asof_adapter_and_content():
    c = cand()
    base = c.candidate_sha256
    assert len(base) == 64 and base == cand().candidate_sha256
    assert c.candidate_ref == f"snapshot:{base}"
    variants = [
        cand(account_id="0000000b-0000-4000-8000-0000000000ff"),
        cand(
            resource="balances",
            positions=(),
            completeness="complete",
            balances=(sp.BalanceRow("cash", "USD", val("1")),),
        ),
        cand(as_of=T0 + timedelta(seconds=1)),
        cand(adapter_version="snaptrade-adapter/2"),
        cand(positions=(pos(units="10.5"),)),
        cand(positions=(pos(mv="1500.26"),)),
    ]
    for v in variants:
        assert v.candidate_sha256 != base


def test_identity_ignores_observed_at_and_row_order():
    a = cand(positions=(pos(INST_A), pos(INST_B)))
    b = cand(positions=(pos(INST_B), pos(INST_A)), observed=T0 + timedelta(hours=3))
    assert a.candidate_sha256 == b.candidate_sha256


def test_identity_distinguishes_zero_null_absent():
    hashes = {
        cand(positions=(pos(cost_basis_total=x),)).candidate_sha256
        for x in (val("0"), NULL, ABSENT, Amount(FieldState.UNSUPPORTED))
    }
    assert len(hashes) == 4


def test_identity_uses_exact_decimal_text_not_float():
    # 0.1 + 0.2 in float is not 0.3: the hash must follow the exact decimal.
    a = cand(positions=(pos(units="0.3"),)).candidate_sha256
    b = cand(positions=(pos(units="0.30"),)).candidate_sha256
    c = cand(positions=(pos(units="0.300000000001"),)).candidate_sha256
    assert a == b != c


# ---- validation (before any database work) -----------------------------------


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"completeness": "partial"}, "incomplete_snapshot"),
        ({"completeness": "legacy_unverified"}, "incomplete_snapshot"),
        ({"resource": "open_lots"}, "unsupported_resource"),
        ({"source_kind": "csv_legacy"}, "unsupported_source_kind"),
        ({"completeness": "complete_empty"}, "row_count_mismatch"),
        ({"positions": (), "completeness": "complete"}, "row_count_mismatch"),
        ({"positions": (pos(), pos())}, "duplicate_row_key"),
        ({"valid_as_of": datetime(2026, 12, 1)}, "naive_timestamp"),
        ({"owner_id": "not-a-uuid"}, "invalid_id"),
        ({"positions": (pos(currency="usd"),)}, "invalid_currency"),
        ({"positions": (pos(units="1.0000000000001"),)}, "scale_overflow"),
        ({"positions": (pos(mv="1" + "0" * 16),)}, "scale_overflow"),
        ({"positions": (pos(price=Amount(FieldState.VALUE, None)),)}, "state_mismatch"),
        (
            {"positions": (pos(price=Amount(FieldState.NULL, Decimal("0"))),)},
            "state_mismatch",
        ),
        ({"positions": (pos(units=Decimal("NaN")),)}, "not_exact_decimal"),
        ({"positions": (pos(row_kind="legacy_lot_row"),)}, "unsupported_row_kind"),
        (
            {"balances": (sp.BalanceRow("cash", "USD", val("1")),)},
            "resource_rows_mismatch",
        ),
        ({"source_ref": "x" * 201}, "too_long"),
    ],
)
def test_refusals_happen_before_any_sql(conn, change, code):
    c = replace(cand(), **change)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=str(uuid.uuid4()))
    assert info.value.code == code
    assert conn.log == []


def test_float_value_is_refused():
    with pytest.raises(sp.PublishRefused) as info:
        sp.validate_candidate(
            cand(positions=(pos(units=Amount(FieldState.VALUE, 1.5)),))  # type: ignore[arg-type]
        )
    assert info.value.code == "not_exact_decimal"


def test_amount_at_exact_max_scale_is_accepted():
    sp.validate_candidate(
        cand(positions=(pos(units="1.000000000001", mv="9999999999999999.99999999"),))
    )


# ---- publish, supersede, empty, partial, out of order -------------------------


def test_first_publish_writes_one_effective_generation(conn):
    r = publish(conn, cand(positions=(pos(INST_A), pos(INST_B))))
    assert r.outcome == sp.OUTCOME_PUBLISHED
    assert r.generation_no == 1 and r.row_count == 2
    eff = conn.effective(ACCOUNT, "positions")
    assert [g["id"] for g in eff] == [r.generation_id]
    assert eff[0]["snapshot_id"] == r.snapshot_id
    st = conn.committed
    assert st.receipts[r.receipt_id]["status"] == "committed"
    assert st.snapshots[r.snapshot_id]["completeness"] == "complete"
    assert len(st.positions) == 2 and len(st.lineage) == 1
    assert st.privacy[0]["class"] == "private_no_model"
    assert conn.commits == 1


def test_values_are_written_exactly_with_states(conn):
    publish(
        conn,
        cand(positions=(pos(units="0.000000000001", mv="0", cost_basis_total=NULL),)),
    )
    row = conn.committed.positions[0]
    assert row["units"] == Decimal("0.000000000001") and row["units_state"] == "value"
    assert row["market_value"] == Decimal("0") and row["market_value_state"] == "value"
    assert row["cost_basis_total"] is None and row["cost_basis_total_state"] == "null"
    for col in sp.POSITION_COLUMNS:
        assert not isinstance(row[col], float), col


def test_newer_snapshot_supersedes_atomically(conn):
    r1 = publish(conn, cand())
    r2 = publish(conn, cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=1)))
    assert r2.outcome == sp.OUTCOME_PUBLISHED and r2.generation_no == 2
    assert r2.superseded_generation_id == r1.generation_id
    gens = conn.committed.generations
    assert gens[r1.generation_id]["effective_marker"] is None
    assert gens[r1.generation_id]["superseded_at"] is not None
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [r2.generation_id]


def test_same_day_later_snapshot_supersedes(conn):
    publish(conn, cand())
    r2 = publish(
        conn, cand(positions=(pos(units="11"),), as_of=T0 + timedelta(hours=2))
    )
    assert r2.outcome == sp.OUTCOME_PUBLISHED and r2.generation_no == 2


def test_same_asof_correction_observed_later_supersedes(conn):
    publish(conn, cand())
    corrected = cand(positions=(pos(units="12"),), observed=T0 + timedelta(hours=6))
    assert publish(conn, corrected).outcome == sp.OUTCOME_PUBLISHED


def test_complete_empty_supersedes_old_holdings(conn):
    publish(conn, cand(positions=(pos(INST_A), pos(INST_B))))
    r = publish(conn, cand(positions=(), as_of=T0 + timedelta(days=1)))
    assert r.outcome == sp.OUTCOME_PUBLISHED and r.row_count == 0
    eff = conn.effective(ACCOUNT, "positions")[0]
    assert (
        conn.committed.snapshots[eff["snapshot_id"]]["completeness"] == "complete_empty"
    )
    assert not [
        p for p in conn.committed.positions if p["snapshot_id"] == eff["snapshot_id"]
    ]


def test_partial_never_replaces_and_writes_nothing(conn):
    r1 = publish(conn, cand())
    before = len(conn.log)
    partial = cand(positions=(), completeness="partial", as_of=T0 + timedelta(days=1))
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, partial, approval_ref=str(uuid.uuid4()))
    assert info.value.code == "incomplete_snapshot"
    assert len(conn.log) == before
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [r1.generation_id]


def test_older_snapshot_is_archived_and_never_moves_pointer_back(conn):
    r_new = publish(conn, cand(as_of=T0 + timedelta(days=2)))
    old = cand(positions=(pos(units="3"),), as_of=T0)
    r_old = publish(conn, old)
    assert r_old.outcome == sp.OUTCOME_ARCHIVED
    assert r_old.generation_id is None and r_old.snapshot_id is not None
    assert conn.committed.receipts[r_old.receipt_id]["status"] == "archived"
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [
        r_new.generation_id
    ]
    assert len(conn.committed.generations) == 1


def test_equal_key_different_content_is_archived(conn):
    publish(conn, cand())
    same_key = cand(positions=(pos(units="99"),))  # same as-of and observed_at
    assert publish(conn, same_key).outcome == sp.OUTCOME_ARCHIVED


def test_balances_resource_publishes_its_own_chain(conn):
    publish(conn, cand())
    bal = cand(
        resource="balances",
        positions=(),
        completeness="complete",
        balances=(
            sp.BalanceRow("cash", "USD", val("100.12345678")),
            sp.BalanceRow("buying_power", "USD", NULL),
        ),
    )
    r = publish(conn, bal)
    assert r.outcome == sp.OUTCOME_PUBLISHED and r.generation_no == 1
    assert len(conn.effective(ACCOUNT, "balances")) == 1
    assert len(conn.effective(ACCOUNT, "positions")) == 1
    amounts = {
        b["component"]: (b["amount"], b["amount_state"])
        for b in conn.committed.balances
    }
    assert amounts == {
        "cash": (Decimal("100.12345678"), "value"),
        "buying_power": (None, "null"),
    }


# ---- replay and crash recovery ------------------------------------------------


def test_replay_ten_times_publishes_once(conn):
    c = cand()
    did = approve(conn, c)
    results = [sp.publish_snapshot(conn, c, approval_ref=did) for _ in range(10)]
    assert results[0].outcome == sp.OUTCOME_PUBLISHED
    assert {r.outcome for r in results[1:]} == {sp.OUTCOME_REPLAYED}
    assert {r.generation_id for r in results} == {results[0].generation_id}
    assert {r.receipt_id for r in results} == {results[0].receipt_id}
    st = conn.committed
    assert len(st.generations) == len(st.receipts) == len(st.snapshots) == 1
    assert len(st.positions) == 1


def test_replay_after_epoch_change_still_reports_published(conn):
    c = cand()
    did = approve(conn, c)
    first = sp.publish_snapshot(conn, c, approval_ref=did)
    conn.seed_epoch(OWNER, 2)  # owner paused after the commit
    again = sp.publish_snapshot(conn, c, approval_ref=did)
    assert again.outcome == sp.OUTCOME_REPLAYED
    assert again.generation_id == first.generation_id


@pytest.mark.parametrize("stage", sp.FAULT_STAGES)
def test_crash_at_any_stage_leaves_nothing_and_retry_is_exactly_once(conn, stage):
    r1 = publish(conn, cand())
    c2 = cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=1))
    did = approve(conn, c2)
    snapshot = repr(conn.committed)

    def fault(at: str) -> None:
        if at == stage:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError):
        sp.publish_snapshot(conn, c2, approval_ref=did, fault=fault)
    assert repr(conn.committed) == snapshot  # nothing half-done is visible
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [r1.generation_id]
    assert conn.in_txn is False

    r2 = sp.publish_snapshot(conn, c2, approval_ref=did)
    assert r2.outcome == sp.OUTCOME_PUBLISHED and r2.generation_no == 2
    assert (
        sp.publish_snapshot(conn, c2, approval_ref=did).outcome == sp.OUTCOME_REPLAYED
    )
    assert len(conn.committed.generations) == 2


def test_lost_commit_ack_is_rolled_back_and_retry_succeeds(conn):
    c = cand()
    did = approve(conn, c)
    conn.fail_commit = True
    with pytest.raises(ConnectionError):
        sp.publish_snapshot(conn, c, approval_ref=did)
    conn.fail_commit = False
    assert conn.committed.generations == {}
    assert (
        sp.publish_snapshot(conn, c, approval_ref=did).outcome == sp.OUTCOME_PUBLISHED
    )


def test_concurrent_duplicate_receipt_resolves_to_replay(conn, monkeypatch):
    """A racing worker commits the same candidate between our check and insert."""
    c = cand()
    did = approve(conn, c)
    other = FakeConn()
    other.committed = conn.committed
    real_execute = sp._insert_receipt  # pylint: disable=protected-access
    raced = []

    def racing(cur, *args, **kwargs):
        if raced:
            return real_execute(cur, *args, **kwargs)
        raced.append(1)
        # The other worker publishes first and commits.
        other.committed = conn.committed
        sp.publish_snapshot(other, c, approval_ref=did)
        conn.committed = other.committed
        # Our in-transaction view must now collide on the receipt key.
        conn.work.receipts.update(other.committed.receipts)
        return real_execute(cur, *args, **kwargs)

    monkeypatch.setattr(sp, "_insert_receipt", racing)
    r = sp.publish_snapshot(conn, c, approval_ref=did)
    monkeypatch.undo()
    assert r.outcome == sp.OUTCOME_REPLAYED
    assert len(conn.committed.generations) == 1


# ---- policy epoch and approval inside the transaction -------------------------


def test_policy_epoch_changed_is_refused_inside_the_transaction(conn):
    c = cand(epoch=1)
    did = approve(conn, c)
    conn.seed_epoch(OWNER, 2)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "policy_epoch_changed"
    assert conn.committed.generations == {} and conn.commits == 0
    i_begin = conn.log.index("BEGIN")
    assert conn.log.index(sp.SQL_EPOCHS) > i_begin
    assert conn.log[-1] == "ROLLBACK"


def test_stale_candidate_epoch_with_fresh_approval_is_refused(conn):
    """The batch was fetched under epoch 1; a pause/resume made epoch 2."""
    c = cand(epoch=1)
    conn.seed_epoch(OWNER, 2)
    did = approve(conn, c, epoch=2)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "policy_epoch_changed"


def test_stale_approval_epoch_is_refused(conn):
    c = cand(epoch=2)
    conn.seed_epoch(OWNER, 2)
    did = approve(conn, c, epoch=1)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "policy_epoch_changed"


def test_no_policy_epoch_is_refused():
    conn = FakeConn()
    c = cand()
    with pytest.raises(sp.PublishRefused) as info:
        publish(conn, c)
    assert info.value.code == "no_policy_epoch"


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ("missing", "approval_missing"),
        ("deferred", "approval_not_accepted"),
        ("rejected", "approval_not_accepted"),
        ("other_candidate", "approval_mismatch"),
    ],
)
def test_approval_must_name_this_exact_candidate(conn, setup, code):
    c = cand()
    did = str(uuid.uuid4())
    if setup in ("deferred", "rejected"):
        conn.seed_decision(OWNER, did, c.candidate_ref, 1, setup)
    elif setup == "other_candidate":
        conn.seed_decision(OWNER, did, cand(positions=(pos(INST_B),)).candidate_ref, 1)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == code
    assert conn.committed.generations == {}


def test_lock_order_and_locking_reads():
    """Chain row FOR UPDATE, receipt/epochs/approval FOR SHARE, one BEGIN/COMMIT."""
    assert sp.SQL_LOCK_CHAIN.rstrip().endswith("FOR UPDATE")
    for sql in (sp.SQL_EPOCHS, sp.SQL_APPROVAL, sp.SQL_RECEIPT):
        assert sql.rstrip().endswith("FOR SHARE")
    assert "REPEATABLE READ" in sp.SQL_ISOLATION


def test_statement_order_in_one_transaction(conn):
    publish(conn, cand())
    publish(conn, cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=1)))
    log = conn.log
    start = len(log) - 1 - log[::-1].index("BEGIN")
    txn = log[start:]
    assert txn[-1] == "COMMIT" and txn.count("BEGIN") == 1
    order = [
        sp.SQL_LOCK_CHAIN,
        sp.SQL_RECEIPT,
        sp.SQL_EPOCHS,
        sp.SQL_APPROVAL,
        sp.SQL_INSERT_SNAPSHOT,
        sp.SQL_INSERT_RECEIPT,
        sp.SQL_SUPERSEDE,
        sp.SQL_INSERT_GENERATION,
    ]
    idx = [txn.index(s) for s in order]
    assert idx == sorted(idx)
    assert conn.autocommitted == []  # nothing ran outside the transaction


def test_refuses_non_portfolio_database():
    conn = FakeConn(database="openbb_fmp_cache_test")
    conn.seed_epoch(OWNER, 1)
    with pytest.raises(sp.PublishRefused) as info:
        publish(conn, cand())
    assert info.value.code == "refused_database"
    assert sp.SQL_INSERT_SNAPSHOT not in conn.log


def test_refuses_non_strict_session():
    conn = FakeConn()
    conn.sql_mode = "NO_ENGINE_SUBSTITUTION"
    conn.seed_epoch(OWNER, 1)
    with pytest.raises(sp.PublishRefused) as info:
        publish(conn, cand())
    assert info.value.code == "non_strict_session"


def test_connect_refuses_live_and_mirror_schemas():
    for name in ("openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache"):
        with pytest.raises(sp.PublishRefused):
            sp.connect_publisher(
                name, connect=lambda *_a, **_k: pytest.fail("connected")
            )


def test_connect_uses_publisher_settings_only(monkeypatch):
    seen = {}

    def fake(database, env_prefix):
        seen.update(database=database, prefix=env_prefix)
        return FakeConn()

    sp.connect_publisher(connect=fake)
    assert seen == {"database": "openbb_portfolio", "prefix": "PDP_PUBLISHER_DB_"}


# ---- privacy canaries ----------------------------------------------------------


def test_no_financial_values_in_logs_reprs_or_errors(conn, caplog):
    secret = pos(
        units=str(CANARY), mv=str(CANARY), cost_basis_per_unit=val("4242.4242")
    )
    c = cand(positions=(secret,))
    with caplog.at_level(logging.DEBUG, logger=sp.__name__):
        r = publish(conn, c)
        older = cand(positions=(secret,), as_of=T0 - timedelta(days=1))
        publish(conn, older)
        bad = replace(c, positions=(pos(units=str(CANARY) + "1" * 6),))
        with pytest.raises(sp.PublishRefused) as info:
            sp.publish_snapshot(conn, bad, approval_ref="x")
    text = " ".join(
        [caplog.text, repr(c), repr(r), str(info.value), repr(info.value), repr(secret)]
    )
    for needle in (str(CANARY), "987654", "4242.4242", "1500.25"):
        assert needle not in text
    assert any("published" in rec.getMessage() for rec in caplog.records)


def test_no_float_or_round_in_publisher_source():
    tree = ast.parse(inspect.getsource(sp))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "float" not in names and "round" not in names
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "quantize" not in attrs


def test_result_counts_only():
    r = sp.PublishResult(
        outcome=sp.OUTCOME_PUBLISHED,
        receipt_id="r",
        receipt_status="committed",
        snapshot_id="s",
        generation_id="g",
        generation_no=1,
        superseded_generation_id=None,
        row_count=3,
    )
    assert r.row_count == 3


def test_acquired_date_and_text_columns_pass_through(conn):
    publish(
        conn,
        cand(
            positions=(
                pos(acquired_date=date(2020, 1, 2), term="LT", share_source="ESPP"),
            )
        ),
    )
    row = conn.committed.positions[0]
    assert (row["acquired_date"], row["term"], row["share_source"]) == (
        date(2020, 1, 2),
        "LT",
        "ESPP",
    )


@pytest.mark.parametrize("outcome", ["rejected", "deferred"])
def test_hold_or_rejection_recorded_after_the_approval_wins(conn, outcome):
    """#1606: any hold or rejection naming the same ref beats an older approval."""
    c = cand([pos()])
    ref = str(uuid.uuid4())  # an automatic (persisted engine) acceptance
    conn.seed_decision(OWNER, ref, c.candidate_ref, 1, decided_by="auto_policy")
    approve(conn, c, outcome=outcome)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=ref)
    assert info.value.code == "approval_overridden"
    assert conn.committed.generations == {}


def test_owner_acceptance_releases_an_automatic_hold(conn):
    c = cand([pos()])
    conn.seed_decision(
        OWNER, str(uuid.uuid4()), c.candidate_ref, 1, "deferred", "auto_policy"
    )
    held = str(uuid.uuid4())
    conn.seed_decision(OWNER, held, c.candidate_ref, 1, "deferred", "owner")
    with pytest.raises(sp.PublishRefused):  # an owner hold is never released
        publish(conn, c)
    del conn.committed.decisions[(OWNER, held)]
    assert publish(conn, c).outcome == "published"


# ---- #1578 F2: a paused or revoked auto policy stops persisted approvals -------


@pytest.mark.parametrize("ended", [True, False])
def test_automatic_approval_needs_its_policy_still_open(conn, ended):
    c = cand([pos()])
    ref = str(uuid.uuid4())
    conn.seed_decision(
        OWNER, ref, c.candidate_ref, 1, decided_by="auto_policy", policy="p1"
    )
    conn.committed.policies["p1"] = datetime(2026, 12, 17, 12) if ended else None
    if not ended:
        assert sp.publish_snapshot(conn, c, approval_ref=ref).outcome == "published"
        return
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=ref)
    assert info.value.code == "approval_policy_ended"
    assert conn.committed.generations == {}
    # an owner acceptance never depends on an auto policy
    assert publish(conn, c).outcome == "published"


def test_automatic_approval_with_a_missing_policy_is_refused(conn):
    c = cand([pos()])
    ref = str(uuid.uuid4())
    conn.seed_decision(
        OWNER, ref, c.candidate_ref, 1, decided_by="auto_policy", policy="gone"
    )
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=ref)
    assert info.value.code == "approval_policy_ended"


def test_policy_check_is_a_locking_read_inside_the_publish_transaction():
    assert sp.SQL_DECISION_POLICY.endswith("FOR SHARE")
    assert sp.SQL_POLICY_OPEN.endswith("FOR SHARE")
    assert "approval_policies" in sp.SQL_POLICY_OPEN


# ---- #1640: publishing after an owner-approved pointer rollback ---------------


def _roll_back(conn: FakeConn, from_id: str, to_id: str) -> None:
    """Mimic what ``pointer_rollback`` commits: an older generation in force."""
    gens = conn.committed.generations
    gens[from_id]["effective_marker"] = None
    gens[from_id]["superseded_at"] = datetime(2026, 12, 9)
    gens[to_id]["effective_marker"] = 1
    gens[to_id]["superseded_at"] = None


def test_publish_after_rollback_supersedes_the_generation_in_force(conn):
    r1 = publish(conn, cand())
    r2 = publish(conn, cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=2)))
    _roll_back(conn, r2.generation_id, r1.generation_id)
    r3 = publish(conn, cand(positions=(pos(units="7"),), as_of=T0 + timedelta(days=3)))
    assert r3.outcome == sp.OUTCOME_PUBLISHED and r3.generation_no == 3
    assert r3.superseded_generation_id == r1.generation_id
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [r3.generation_id]
    gens = conn.committed.generations
    assert gens[r1.generation_id]["superseded_at"] is not None
    assert sp.SQL_LOCK_EFFECTIVE in conn.log


def test_after_rollback_newness_is_judged_against_the_generation_in_force(conn):
    r1 = publish(conn, cand())
    r2 = publish(conn, cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=4)))
    _roll_back(conn, r2.generation_id, r1.generation_id)
    # older than the rolled-away head, newer than the generation in force
    mid = publish(conn, cand(positions=(pos(units="5"),), as_of=T0 + timedelta(days=1)))
    assert mid.outcome == sp.OUTCOME_PUBLISHED and mid.generation_no == 3
    # older than the generation in force: archived, the pointer stays
    old = publish(conn, cand(positions=(pos(units="2"),), as_of=T0 - timedelta(days=1)))
    assert old.outcome == sp.OUTCOME_ARCHIVED
    assert [g["id"] for g in conn.effective(ACCOUNT, "positions")] == [
        mid.generation_id
    ]


def test_normal_chain_never_runs_the_effective_lock(conn):
    publish(conn, cand())
    publish(conn, cand(positions=(pos(INST_B),), as_of=T0 + timedelta(days=1)))
    assert sp.SQL_LOCK_EFFECTIVE not in conn.log
    assert sp.SQL_LOCK_EFFECTIVE.rstrip().endswith("FOR UPDATE")

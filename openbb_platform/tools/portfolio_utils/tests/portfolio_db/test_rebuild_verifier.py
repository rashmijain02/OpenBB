"""SC-017 (#1649): rebuild verifier for accepted canonical generations, unit tests.

Every generation here is written by the REAL publishers (``publish_snapshot``,
``publish_activities``) into their in-memory fakes; the verifier then reads that
state through ``verifier_fakes`` (its named SQL only). The live counterpart, on a
throwaway MySQL 8.4 as a user holding only the reader grants, is
``test_rebuild_verifier_live.py``.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import ast
import inspect
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db import rebuild_verifier as rv
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    legacy_generations as lgen,
    snapshots as sp,
)
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from . import activity_fakes, snapshot_fakes
from .verifier_fakes import VerifyConn

OWNER = "0000000a-0000-4000-8000-000000000001"
ACCOUNT = "0000000b-0000-4000-8000-000000000002"
INST_A = "0000000c-0000-4000-8000-000000000003"
INST_B = "0000000c-0000-4000-8000-000000000004"
BINDING = "0000000d-0000-4000-8000-000000000005"
BATCH = "0000000e-0000-4000-8000-000000000006"
REMOTE_ACCOUNT = "remote-acct-canary-77"
OTHER_ACCOUNT = "0000000b-0000-4000-8000-000000000009"
OTHER_BINDING = "0000000d-0000-4000-8000-000000000008"
T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
CANARY = Decimal("987654.32109876")  # must never reach the output


def val(x) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)


def pos(inst=INST_A, units="10", mv="1500.25", **kw) -> sp.PositionRow:
    base = {
        "instrument_id": inst,
        "position_discriminator": "",
        "currency": "USD",
        "units": val(units),
        "price": val("150.025"),
        "market_value": val(mv),
        "cost_basis_total": NULL,
        "cost_basis_per_unit": val("120.5"),
    }
    base.update(kw)
    return sp.PositionRow(**base)


def cand(rows=None, **kw) -> sp.SnapshotCandidate:
    rows = (pos(), pos(INST_B, "2.5", str(CANARY))) if rows is None else tuple(rows)
    base = {
        "owner_id": OWNER,
        "account_id": ACCOUNT,
        "resource": "positions",
        "source_kind": "snaptrade",
        "valid_as_of": T0,
        "observed_at": T0 + timedelta(minutes=5),
        "completeness": "complete" if rows else "complete_empty",
        "adapter_version": "snaptrade-adapter/1",
        "normalizer_version": "snaptrade-normalize/1",
        "source_ref": f"batch:{BATCH}",
        "policy_epoch": 1,
        "positions": rows,
    }
    base.update(kw)
    return sp.SnapshotCandidate(**base)


def balances_cand(**kw) -> sp.SnapshotCandidate:
    return cand(
        [],
        resource="balances",
        completeness="complete",
        positions=(),
        balances=(
            sp.BalanceRow("cash", "USD", val("100.50")),
            sp.BalanceRow("net_value", "USD", val(str(CANARY))),
        ),
        **kw,
    )


def publish(pub, c, decided_by="owner"):
    did = str(uuid.uuid4())
    pub.seed_decision(OWNER, did, c.candidate_ref, 1, decided_by=decided_by)
    return sp.publish_snapshot(pub, c, approval_ref=did)


def _mirror_positions(rows):
    return [
        (
            f"rid-{p.instrument_id[-1]}",
            p.position_discriminator,
            p.units.value,
            p.units.state.value,
            p.price.value,
            p.price.state.value,
            p.cost_basis_per_unit.value,
            p.cost_basis_per_unit.state.value,
            "per_unit",
            p.currency,
            None if p.cash_equivalent is None else int(p.cash_equivalent),
        )
        for p in rows
    ]


def world(c: sp.SnapshotCandidate | None = None, *, mirror=True, **kw):
    """Publish ``c`` with the real publisher, then seed the matching mirror."""
    c = c or cand()
    pub = snapshot_fakes.FakeConn()
    pub.seed_epoch(OWNER, 1)
    res = publish(pub, c, **kw)
    assert res.outcome == sp.OUTCOME_PUBLISHED
    v = VerifyConn(pub)
    if mirror:
        resource = rv.MIRROR_RESOURCE[c.resource]
        v.mirror.batches[BATCH] = {
            "id": BATCH,
            "binding_id": BINDING,
            "remote_account_id": REMOTE_ACCOUNT,
            "resource": resource,
            "completion_state": c.completeness,
            "row_count": len(c.rows),
            "adapter_version": c.adapter_version,
            "committed_at": T0,
        }
        if c.resource == "positions":
            v.mirror.positions[BATCH] = _mirror_positions(c.positions)
            v.aliases = {
                f"snaptrade:rid-{p.instrument_id[-1]}": p.instrument_id
                for p in c.positions
            }
        else:
            v.mirror.balances[BATCH] = [
                (b.component, b.currency, b.amount.value, b.amount.state.value)
                for b in c.balances
            ]
        v.links.add((OWNER, ACCOUNT, "snaptrade", BINDING, REMOTE_ACCOUNT))
    return v, res


def verify(v, resource="positions", generation=1, **kw):
    return rv.verify_generation(v, OWNER, ACCOUNT, resource, generation, **kw)


def _never_wrote(v: VerifyConn) -> None:
    assert v.commits == 0 and v.rollbacks == 1 and v.began == 1
    for sql in v.log:
        assert sql.startswith(rv.READ_PREFIXES), sql
        assert not any(w in sql.upper() for w in ("INSERT", "UPDATE ", "DELETE"))


# ---- match ------------------------------------------------------------------------


def test_positions_generation_rebuilds_and_matches_receipt_and_mirror():
    v, res = world()
    out = verify(v)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    assert out.generation_id == res.generation_id and out.receipt_id == res.receipt_id
    assert out.rows == 2 and out.mismatches == []
    for name in (
        "snapshot.candidate_sha256",
        "receipt.candidate_sha256",
        "decision.candidate_ref",
        "decision.owner_review_sha256",
        "lineage",
        "mirror.account_link",
        "mirror_rebuild.candidate_sha256",
    ):
        assert out.checks[name] == rv.OK, name
    sha = cand().candidate_sha256
    assert out.hashes["rebuilt"] == out.hashes["mirror_rebuilt"] == sha[:12]
    assert out.mirror["carried_fields"] == [
        "acquired_date",
        "cost_basis_total",
        "counted_in_cash",
        "market_value",
        "row_kind",
        "share_source",
        "term",
    ]
    _never_wrote(v)


def test_generation_by_id_and_balances_with_mirror_match():
    v, res = world(balances_cand())
    out = verify(v, "balances", res.generation_id)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    assert out.checks["mirror_rebuild.candidate_sha256"] == rv.OK
    assert out.mirror["carried_fields"] == ["sign_convention"]


def test_csv_generation_matches_without_mirror_and_auto_policy_skips_review():
    v, _ = world(cand(source_kind="csv_import"), mirror=False, decided_by="auto_policy")
    out = verify(v)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    assert out.checks["mirror"] == rv.SKIPPED
    assert out.checks["decision.owner_review_sha256"] == rv.SKIPPED


# ---- match without the required mirror rebuild ------------------------------------


def test_no_mirror_on_a_snaptrade_generation_is_not_a_plain_match():
    v, _ = world()
    out = verify(v, mirror_database=None)
    assert out.status == rv.STATUS_MATCH_WITHOUT_MIRROR, out.as_dict()
    assert out.checks["mirror"] == rv.NOT_CHECKED
    assert out.mirror["reason"] == "mirror_disabled"
    assert rv.EXIT_CODES[out.status] not in (0, 3, 4, 5, 6)


def test_csv_generation_on_a_snaptrade_linked_account_is_not_a_plain_match():
    v, _ = world(cand(source_kind="csv_import", source_ref="csv:x"), mirror=False)
    v.links.add((OWNER, ACCOUNT, "snaptrade", BINDING, REMOTE_ACCOUNT))
    out = verify(v)
    assert out.status == rv.STATUS_MATCH_WITHOUT_MIRROR, out.as_dict()
    assert out.mirror["reason"] == "snaptrade_linked_account_without_batch"


def _forge(v: VerifyConn, res, forged: sp.SnapshotCandidate) -> None:
    """Storage-level edit with every stored hash recomputed (reviewer probe C)."""
    snap = v.state.snapshots[res.snapshot_id]
    snap["source_kind"] = forged.source_kind
    snap["source_ref"] = forged.source_ref
    snap["candidate_sha256"] = forged.candidate_sha256
    receipt = v.state.receipts[res.receipt_id]
    receipt["source_kind"] = forged.source_kind
    receipt["candidate_sha256"] = forged.candidate_sha256
    for lg in v.state.lineage:
        if lg["canonical_ref"] == res.snapshot_id:
            lg["source_kind"], lg["source_ref"] = forged.source_kind, forged.source_ref
    for p in v.state.positions:
        if p["instrument_id"] == INST_A:
            p["units"] = forged.positions[0].units.value
    (owner, did), (outcome, _ref, epoch) = next(iter(v.state.decisions.items()))
    v.state.decisions[(owner, did)] = (outcome, forged.candidate_ref, epoch)


def test_source_kind_flipped_to_csv_with_recomputed_hashes_never_matches():
    rows = (pos(units="11"), pos(INST_B, "2.5", str(CANARY)))
    # keeps the batch source_ref: the mirror still runs and catches the units
    v, res = world()
    _forge(v, res, cand(rows, source_kind="csv_import"))
    out = verify(v)
    assert out.status == rv.STATUS_MISMATCH, out.as_dict()
    assert out.mismatches == ["mirror_rebuild.candidate_sha256"]
    assert out.field_mismatches == {"units": 1}
    # also repoints source_ref (and lineage): no batch left to check against
    v, res = world()
    _forge(v, res, cand(rows, source_kind="csv_import", source_ref="csv:forged"))
    out = verify(v)
    assert out.status == rv.STATUS_MATCH_WITHOUT_MIRROR, out.as_dict()
    assert out.checks["mirror"] == rv.NOT_CHECKED


def test_complete_empty_generation_matches():
    v, _ = world(cand([]))
    out = verify(v)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    assert out.rows == 0


# ---- mismatch ---------------------------------------------------------------------


def _first_position(v: VerifyConn) -> dict:
    return next(p for p in v.state.positions if p["instrument_id"] == INST_A)


def test_tampered_mirror_carried_fact_is_a_mismatch_named_by_field():
    v, _ = world()
    _first_position(v)["units"] = Decimal("11")
    out = verify(v)
    assert out.status == rv.STATUS_MISMATCH
    assert out.mismatches == [
        "decision.candidate_ref",
        "decision.owner_review_sha256",
        "receipt.candidate_sha256",
        "snapshot.candidate_sha256",
    ]
    # the mirror still rebuilds the accepted generation, and names the field
    assert out.checks["mirror_rebuild.candidate_sha256"] == rv.OK
    assert out.field_mismatches == {"units": 1}


def test_tampered_fact_outside_the_mirror_fails_both_rebuilds():
    v, _ = world()
    _first_position(v)["market_value"] = Decimal("1500.26")
    out = verify(v)
    assert out.status == rv.STATUS_MISMATCH
    assert "mirror_rebuild.candidate_sha256" in out.mismatches
    assert "receipt.candidate_sha256" in out.mismatches


def test_tampered_state_zero_versus_null_is_a_mismatch():
    v, _ = world()
    p = _first_position(v)
    p["cost_basis_total"], p["cost_basis_total_state"] = Decimal("0"), "value"
    assert verify(v).status == rv.STATUS_MISMATCH


def test_tampered_mirror_row_is_a_mismatch_of_the_mirror_rebuild_only():
    v, _ = world()
    row = list(v.mirror.positions[BATCH][0])
    row[4] = Decimal("150.03")  # price
    v.mirror.positions[BATCH][0] = tuple(row)
    out = verify(v)
    assert out.status == rv.STATUS_MISMATCH
    assert out.mismatches == ["mirror_rebuild.candidate_sha256"]
    assert out.field_mismatches == {"price": 1}


def test_tampered_receipt_hash_counts_and_balance_amount():
    v, res = world()
    v.state.receipts[res.receipt_id]["candidate_sha256"] = "f" * 64
    v.state.receipts[res.receipt_id]["record_counts"] = '{"positions": 3, "rows": 3}'
    out = verify(v)
    assert {"receipt.candidate_sha256", "receipt.record_counts"} <= set(out.mismatches)
    vb, _ = world(balances_cand())
    vb.state.balances[0]["amount"] = Decimal("100.51")
    outb = verify(vb, "balances")
    assert outb.status == rv.STATUS_MISMATCH
    assert outb.field_mismatches == {"amount": 1}


def test_extra_row_wrong_account_link_and_decision_are_mismatches():
    v, _ = world()
    v.state.positions.append(dict(_first_position(v), position_discriminator="x"))
    v.links.clear()
    out = verify(v)
    assert {"rows.count", "mirror.account_link", "mirror.row_keys"} <= set(
        out.mismatches
    )
    v2, _ = world()
    did = next(iter(v2.state.decisions))[1]
    v2.pub.review[did] = "0" * 64
    assert verify(v2).mismatches == ["decision.owner_review_sha256"]


# ---- evidence missing ---------------------------------------------------------------


def test_missing_child_rows_is_evidence_missing_not_a_crash():
    v, _ = world()
    v.state.positions.clear()
    out = verify(v)
    assert out.status == rv.STATUS_EVIDENCE_MISSING
    assert out.checks["rows"] == rv.MISSING


def test_mirror_batch_past_retention_is_evidence_missing():
    v, _ = world()
    v.mirror.batches.clear()
    out = verify(v)
    assert out.status == rv.STATUS_EVIDENCE_MISSING
    assert out.checks["mirror"] == rv.MISSING
    # canonical evidence still rebuilt and matched
    assert out.checks["receipt.candidate_sha256"] == rv.OK


def test_missing_snapshot_header_alias_and_lineage():
    v, res = world()
    v.aliases.clear()
    out = verify(v)
    assert out.status == rv.STATUS_EVIDENCE_MISSING
    assert out.checks["mirror.instrument_mapping"] == rv.MISSING
    v.state.lineage.clear()
    assert verify(v).checks["lineage"] == rv.MISSING
    v.state.snapshots.pop(res.snapshot_id)
    out = verify(v)
    assert out.status == rv.STATUS_EVIDENCE_MISSING
    assert out.checks["snapshot"] == rv.MISSING


# ---- csv_legacy generations (#1625, review finding 1) --------------------------------

LEGACY_REF = "legacy:Portfolio_Positions:2026-12-01:0123456789abcdef"


def _legacy_world():
    """Lay out a generation exactly as the legacy generations step writes it."""
    c = cand(
        source_kind="csv_import",
        source_ref=LEGACY_REF,
    )
    v, res = world(c, mirror=False)
    snap = v.state.snapshots[res.snapshot_id]
    snap["source_kind"] = "csv_legacy"
    snap["completeness"] = "legacy_unverified"
    snap["adapter_version"] = "legacy_import/1"
    snap["normalizer_version"] = None  # the importer leaves it unset
    snap["candidate_sha256"] = "f" * 64  # the importer's keyed hash
    receipt = v.state.receipts[res.receipt_id]
    receipt["source_kind"] = "csv_legacy"
    receipt["candidate_sha256"] = lgen.receipt_sha256(res.snapshot_id)
    receipt["approval_ref"] = None
    receipt["policy_epoch"] = 0
    for row in v.state.lineage:
        if row["canonical_ref"] == res.snapshot_id:
            row["source_kind"] = "csv_legacy"
            row["normalizer_version"] = lgen.PUBLISHER_VERSION
    return v, res


def test_legacy_generation_is_legacy_unverified_not_a_tamper_mismatch():
    v, _res = _legacy_world()
    out = verify(v)
    assert out.status == rv.STATUS_LEGACY_UNVERIFIED, out.as_dict()
    assert out.mismatches == []
    assert out.checks["snapshot.candidate_sha256"] == rv.NOT_REBUILDABLE
    assert out.checks["decision"] == rv.SKIPPED
    assert out.checks["lineage"] == rv.OK
    assert out.as_dict()["legacy"] == {"reason": "importer_hash_not_rebuildable"}
    assert rv.EXIT_CODES[out.status] not in (0, 3, 4, 5, 6, 7)
    _never_wrote(v)


def _tamper_receipt(v, res):
    v.state.receipts[res.receipt_id]["candidate_sha256"] = "0" * 64


def _tamper_approval(v, res):
    v.state.receipts[res.receipt_id]["approval_ref"] = str(uuid.uuid4())


def _tamper_label(v, res):
    v.state.snapshots[res.snapshot_id]["completeness"] = "complete"


def _tamper_adapter(v, res):
    v.state.snapshots[res.snapshot_id]["adapter_version"] = "snaptrade-adapter/1"


def _tamper_lineage(v, res):
    for row in v.state.lineage:
        if row["canonical_ref"] == res.snapshot_id:
            row["source_ref"] = "legacy:elsewhere"


def _tamper_extra_row(v, _res):
    v.state.positions.append(dict(v.state.positions[0], instrument_id=OTHER_ACCOUNT))


def _tamper_source_flip(v, res):
    v.state.receipts[res.receipt_id]["source_kind"] = "csv_import"


@pytest.mark.parametrize(
    ("tamper", "check"),
    [
        (_tamper_receipt, "receipt.candidate_sha256"),
        (_tamper_approval, "receipt.approval_ref"),
        (_tamper_label, "legacy.completeness"),
        (_tamper_adapter, "legacy.adapter_version"),
        (_tamper_lineage, "lineage"),
        (_tamper_extra_row, "rows.count"),
        (_tamper_source_flip, "receipt.source_kind"),
    ],
)
def test_tampered_legacy_generation_is_still_a_mismatch(tamper, check):
    v, res = _legacy_world()
    tamper(v, res)
    out = verify(v)
    assert out.status == rv.STATUS_MISMATCH, out.as_dict()
    assert check in out.mismatches


# ---- erased and not found -----------------------------------------------------------


def _erase(v: VerifyConn, res) -> None:
    """Leave what ``erasure_mysql`` leaves: no generation/snapshot, receipt ``erased``."""
    v.state.generations.pop(res.generation_id)
    v.state.snapshots.pop(res.snapshot_id)
    v.state.positions.clear()
    v.state.receipts[res.receipt_id]["status"] = "erased"
    v.mirror.batches.clear()
    v.tombstones.append(BINDING)  # the binding linked to ACCOUNT


def test_erased_generation_answers_erased_not_a_crash():
    v, res = world()
    _erase(v, res)
    for gen in (1, res.generation_id):
        out = verify(v, generation=gen)
        assert out.status == rv.STATUS_ERASED
        assert out.checks == {"generation": rv.ERASED}


def test_generation_whose_receipt_is_erased_answers_erased():
    v, res = world()
    v.state.receipts[res.receipt_id]["status"] = "erased"
    assert verify(v).status == rv.STATUS_ERASED


def _absent(v, account=ACCOUNT, resource="positions", generation=None):
    gen = generation or str(uuid.uuid4())
    out = rv.verify_generation(v, OWNER, account, resource, gen)
    return out.status, out.erasure_possible


def test_unknown_generation_is_not_found_unless_its_account_and_target_were_erased():
    v, res = world()
    nf = (rv.STATUS_NOT_FOUND, False)
    assert _absent(v, generation=7) == nf
    v.tombstones.append(OTHER_BINDING)  # a tombstone alone is not enough
    assert _absent(v) == nf
    v.state.receipts[res.receipt_id]["status"] = "erased"
    # owner-level evidence only: the tombstoned binding is not linked to ACCOUNT
    assert _absent(v) == (rv.STATUS_NOT_FOUND, True)
    v.tombstones.append(BINDING)
    assert _absent(v) == (rv.STATUS_ERASED, False)
    # an unrelated account of the same owner (no link to an erased binding)
    assert _absent(v, OTHER_ACCOUNT) == (rv.STATUS_NOT_FOUND, True)
    v.links.add((OWNER, OTHER_ACCOUNT, "csv_import", BINDING, "x"))
    assert _absent(v, OTHER_ACCOUNT) == (rv.STATUS_NOT_FOUND, True)
    # another resource of the same owner had nothing erased
    assert _absent(v, resource="balances") == nf
    # only CSV receipts erased-marked: not a SnapTrade erasure
    v.state.receipts[res.receipt_id]["source_kind"] = "csv_import"
    assert _absent(v) == nf


def test_mirror_erased_while_generation_kept_is_evidence_missing():
    v, _ = world()
    v.mirror.batches.clear()
    v.tombstones.append(OTHER_BINDING)  # not this account's binding
    assert verify(v).checks["mirror"] == rv.MISSING
    v.tombstones.append(BINDING)
    out = verify(v)
    assert out.status == rv.STATUS_EVIDENCE_MISSING
    assert out.checks["mirror"] == rv.ERASED


# ---- activities ---------------------------------------------------------------------


def _activity_world(**fields):
    pub = activity_fakes.FakeConn()
    pub.seed_epoch(OWNER, 1)
    row = ap.ActivityRevisionRow(
        lineage_key="snaptrade:bind1:acct1:aaaa",
        activity_class="buy",
        trade_date=T0.date(),
        original_type="BUY",
        currency="USD",
        valid_as_of=T0,
        instrument_id=INST_A,
        units=val("10"),
        amount=val(str(-CANARY)),
        description="synthetic canary text",
    )
    row = replace(row, **fields)
    c = ap.ActivityCandidate(
        owner_id=OWNER,
        account_id=ACCOUNT,
        source_kind="snaptrade",
        valid_as_of=T0,
        observed_at=T0 + timedelta(minutes=5),
        adapter_version="a/1",
        normalizer_version="n/1",
        source_ref=f"batch:{BATCH}",
        policy_epoch=1,
        rows=(row,),
    )
    did = str(uuid.uuid4())
    pub.seed_decision(
        OWNER,
        did,
        c.revision_ref(row),
        1,
        outcome="accepted",
        review=c.candidate_sha256,
    )
    res = ap.publish_activities(pub, c, approvals={row.lineage_key: did})
    assert res.outcome == "published"
    return VerifyConn(pub), res, row, c


def test_activity_generation_rebuilds_revision_hashes():
    v, res, row, c = _activity_world()
    out = verify(v, "activities")
    # SnapTrade activities are not projected from the mirror: never a plain match
    assert out.status == rv.STATUS_MATCH_WITHOUT_MIRROR, out.as_dict()
    assert out.checks["mirror"] == rv.NOT_CHECKED
    assert out.checks["revisions.content_sha256"] == rv.OK
    assert out.checks["receipt.candidate_sha256"] == rv.NOT_REBUILDABLE
    assert out.rows == 1 and out.generation_id == res.generation_id
    # a cancellation (lifecycle not stored) still rebuilds
    cancel = replace(
        row, lifecycle="cancelled", supersedes_content_sha256=row.content_sha256
    )
    did = str(uuid.uuid4())
    c2 = replace(c, rows=(cancel,), source_ref="b2")
    v.pub.seed_decision(
        OWNER,
        did,
        c2.revision_ref(cancel),
        1,
        outcome="accepted",
        review=c2.candidate_sha256,
    )
    ap.publish_activities(v.pub, c2, approvals={cancel.lineage_key: did})
    v.state = v.pub.committed
    assert verify(v, "activities", 2).status == rv.STATUS_MATCH_WITHOUT_MIRROR


def test_negative_zero_amount_matches_the_stored_zero():
    """#1704: the publisher hashes ``Decimal('-0')`` as ``"-0"`` but MySQL
    stores and returns ``0``; the verifier tries both signs of a stored zero.
    """
    v, _, _, _ = _activity_world(fee=val("-0"))
    rev = next(iter(v.state.revisions.values()))
    rev["fee"] = Decimal("0E-8")  # as DECIMAL(24,8) reads it back
    out = verify(v, "activities")
    assert out.checks["revisions.content_sha256"] == rv.OK, out.as_dict()
    assert "revision_content" not in out.field_mismatches


def test_tampered_activity_revision_is_a_mismatch():
    v, _, _, _ = _activity_world()
    rev = next(iter(v.state.revisions.values()))
    rev["amount"] = Decimal("-1")
    out = verify(v, "activities")
    assert out.status == rv.STATUS_MISMATCH
    assert out.field_mismatches == {"revision_content": 1}
    rev2 = next(iter(v.state.revisions.values()))
    v.state.revisions.clear()
    assert rev2 and verify(v, "activities").status == rv.STATUS_EVIDENCE_MISSING


# ---- redaction, read-only, refusals, CLI ------------------------------------------------


def test_output_and_logs_carry_no_amounts_symbols_or_account_ids(caplog):
    caplog.set_level("DEBUG")
    v, _ = world()
    _first_position(v)["units"] = Decimal("11")
    va, _, _, _ = _activity_world()
    bodies = [
        json.dumps(verify(v).as_dict(), default=str),
        json.dumps(verify(va, "activities").as_dict(), default=str),
    ]
    text = "\n".join(bodies) + caplog.text
    for secret in (
        ACCOUNT,
        INST_A,
        INST_B,
        REMOTE_ACCOUNT,
        "rid-3",
        str(CANARY),
        "987654",
        "1500.25",
        "150.025",
        "canary text",
        cand().candidate_sha256,  # full hashes are never printed, prefixes only
    ):
        assert secret not in text, secret


def test_never_writes_and_rolls_back_even_on_error():
    v, _ = world()
    verify(v)
    _never_wrote(v)

    class Boom(VerifyConn):
        def cursor(self):
            cur = super().cursor()
            real = cur.execute

            def execute(sql, params=None):
                if sql == rv.SQL_RECEIPT:
                    raise RuntimeError(1146, "table missing")
                return real(sql, params)

            cur.execute = execute
            return cur

    b = Boom(v.pub)
    with pytest.raises(rv.VerifyError) as info:
        verify(b)
    assert str(info.value) == "database error: RuntimeError errno=1146"
    assert b.rollbacks == 1 and b.commits == 0


@pytest.mark.parametrize("where", ["cursor", "session", "begin"])
def test_driver_error_before_the_run_is_redacted_and_rolled_back(where, monkeypatch):
    """Errors from cursor(), the session check or BEGIN: class and errno only."""
    monkeypatch.setenv("IMPORT_WIZARD_OWNER_ID", OWNER)
    v, _ = world()
    detail = "Access denied for user 'verifier_u'@'10.9.8.7'"

    class Boom(VerifyConn):
        def cursor(self):
            if where == "cursor":
                raise RuntimeError(1045, detail)
            cur = super().cursor()
            real = cur.execute
            bad = rv.SQL_DATABASE if where == "session" else rv.SQL_BEGIN

            def execute(sql, params=None):
                if sql == bad:
                    raise RuntimeError(2013, detail)
                return real(sql, params)

            cur.execute = execute
            return cur

    b = Boom(v.pub)
    with pytest.raises(rv.VerifyError) as info:
        verify(b)
    code = 1045 if where == "cursor" else 2013
    assert str(info.value) == f"database error: RuntimeError errno={code}"
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert b.rollbacks == 1 and b.commits == 0
    lines: list[str] = []
    base = ["--owner", OWNER, "--account", ACCOUNT, "--resource", "positions"]
    rc = rv.main([*base, "--generation", "1"], connect=lambda: b, out=lines.append)
    assert rc == 1 and "verifier_u" not in lines[-1] and "10.9.8.7" not in lines[-1]


def test_every_statement_is_a_read():
    names = [n for n in dir(rv) if n.startswith("SQL_")]
    stmts = [getattr(rv, n) for n in names] + list(rv.mirror_sql("x").values())
    for sql in stmts:
        assert sql.startswith(rv.READ_PREFIXES), sql
        assert "FOR UPDATE" not in sql and "FOR SHARE" not in sql


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("bad", ACCOUNT, "positions", 1), "invalid_id"),
        ((OWNER, ACCOUNT, "orders", 1), "unsupported_resource"),
        ((OWNER, ACCOUNT, "positions", 0), "invalid_generation"),
        ((OWNER, ACCOUNT, "positions", "nope"), "invalid_generation"),
        ((OWNER, ACCOUNT, "positions", True), "invalid_generation"),
    ],
)
def test_invalid_requests_are_refused_before_any_sql(args, code):
    v, _ = world()
    with pytest.raises(rv.VerifyRefused) as info:
        rv.verify_generation(v, *args)
    assert info.value.code == code and v.log == []


def test_wrong_schema_and_bad_mirror_name_are_refused():
    v, _ = world()
    v.database = "openbb_fmp_cache_test"
    with pytest.raises(rv.VerifyRefused) as info:
        verify(v)
    assert info.value.code == "refused_database"
    with pytest.raises(rv.VerifyRefused) as info:
        verify(v, mirror_database="x`; DROP")
    assert info.value.code == "invalid_mirror_schema"
    with pytest.raises(rv.VerifyRefused):
        rv.connect_verifier("openbb_snaptrade_cache", connect=lambda *a, **k: None)


def test_verifier_reuses_the_publisher_hash_code():
    """No second copy of the normalization or hash (AST, not text)."""
    tree = ast.parse(inspect.getsource(rv))
    imported = {
        a.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for a in node.names
    }
    assert not imported & {"hashlib", "hmac", "sha256_json", "canon_amount"}
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert {"candidate_sha256", "content_sha256", "candidate_ref"} <= attrs


def test_cli_exit_codes_json_and_grants(monkeypatch):
    monkeypatch.setenv("IMPORT_WIZARD_OWNER_ID", OWNER)
    lines: list[str] = []
    assert rv.main(["--emit-grants"], out=lines.append) == 0
    assert "GRANT SELECT (" in lines[0] and "INSERT" not in lines[0]
    assert "amount" not in lines[0]
    v, res = world()
    base = ["--owner", OWNER, "--account", ACCOUNT, "--resource", "positions"]
    lines.clear()
    assert (
        rv.main([*base, "--generation", "1"], connect=lambda: v, out=lines.append) == 0
    )
    body = json.loads(lines[-1])
    assert body["status"] == "match" and body["generation_id"] == res.generation_id
    assert v.closed
    assert (
        rv.main(
            [*base, "--generation", "1", "--no-mirror"],
            connect=lambda: v,
            out=lines.append,
        )
        == 7
    )
    assert json.loads(lines[-1])["status"] == rv.STATUS_MATCH_WITHOUT_MIRROR
    _first_position(v)["units"] = Decimal("12")
    assert (
        rv.main([*base, "--generation", "1"], connect=lambda: v, out=lines.append) == 3
    )
    assert (
        rv.main([*base, "--generation", "9"], connect=lambda: v, out=lines.append) == 6
    )
    assert (
        rv.main(
            [*base, "--generation", "1", "--no-mirror"],
            connect=lambda: v,
            out=lines.append,
        )
        == 3
    )
    assert json.loads(lines[-1])["checks"]["mirror"] == rv.NOT_CHECKED
    v.mirror.batches.clear()
    _first_position(v)["units"] = Decimal("10")
    assert (
        rv.main([*base, "--generation", "1"], connect=lambda: v, out=lines.append) == 4
    )
    v.state.receipts[res.receipt_id]["status"] = "erased"
    assert (
        rv.main([*base, "--generation", "1"], connect=lambda: v, out=lines.append) == 5
    )
    assert rv.main(base, connect=lambda: v, out=lines.append) == 2
    assert (
        rv.main(
            ["--owner", "x", *base[2:], "--generation", "1"],
            connect=lambda: v,
            out=lines.append,
        )
        == 2
    )

    def fail():
        raise OSError("no route")

    assert rv.main([*base, "--generation", "1"], connect=fail, out=lines.append) == 1
    assert json.loads(lines[-1]) == {"error": "connect_failed", "class": "OSError"}


# ---- #1696: the operator CLI is bound to the configured owner ---------------------


@pytest.mark.parametrize(
    ("environ", "code"),
    [
        ({}, "owner_unconfigured"),
        (
            {"IMPORT_WIZARD_OWNER_ID": "0000000a-0000-4000-8000-0000000000ff"},
            "owner_mismatch",
        ),
    ],
)
def test_cli_requires_the_owner_binding(environ, code):
    connects: list[int] = []

    def connect():
        connects.append(1)
        raise AssertionError("must not connect")

    lines: list[str] = []
    args = ["--owner", OWNER, "--account", ACCOUNT, "--resource", "positions"]
    rc = rv.main(
        [*args, "--generation", "1"], connect=connect, out=lines.append, environ=environ
    )
    assert rc == 2 and json.loads(lines[-1]) == {"refused": code}
    assert connects == []


def test_cli_with_the_owner_binding_verifies():
    v, _ = world()
    lines: list[str] = []
    args = ["--owner", OWNER, "--account", ACCOUNT, "--resource", "positions"]
    rc = rv.main(
        [*args, "--generation", "1"],
        connect=lambda: v,
        out=lines.append,
        environ={"IMPORT_WIZARD_OWNER_ID": OWNER},
    )
    assert rc == 0 and json.loads(lines[-1])["status"] == "match"

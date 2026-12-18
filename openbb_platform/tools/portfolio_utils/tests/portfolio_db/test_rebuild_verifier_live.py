"""Opt-in live test: SC-017 rebuild verifier on MySQL 8.4 (#1649).

Publishes synthetic generations with the REAL publishers (as ``pdp_publisher``),
seeds the matching source-mirror batch, then verifies them as a user holding only
``pdp_reader``, ``pdp_mirror_reader`` and the emitted ``pdp_generation_verifier``
column grants (:func:`rebuild_verifier.grants_sql`). Covers match (positions,
balances, activities, CSV), a tampered stored fact, a mirror batch past retention,
and an erased generation after a real owner-confirmed local erasure.

Gated and guarded exactly like ``test_ddl_live_smoke.py``: a THROWAWAY loopback
server (never port 3306), scratch schemas dropped afterwards. Driven by
``scripts/pdp_rebuild_verifier_live.sh``. All data is synthetic; no SnapTrade or
brokerage call is made.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db import rebuild_verifier as rv
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mirror

from . import (
    test_activity_publisher_live as al,
    test_snapshot_publisher_live as sl,
)
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

REMOTE = "acct-live-1"


class Verifier:
    def __init__(self, w: World, user: tuple[str, str]) -> None:
        self.w, self.user = w, user

    def conn(self):
        conn = _connect(self.w.s.cfg, self.w.s.core_db, *self.user)
        conn.autocommit(False)
        return conn

    def verify(
        self, resource: str, generation, mirror_db: str | None = "", account=None
    ) -> rv.VerifyResult:
        conn = self.conn()
        try:
            return rv.verify_generation(
                conn,
                self.w.owner,
                account or self.w.account,
                resource,
                generation,
                database=self.w.s.core_db,
                mirror_database=self.w.s.mirror_db if mirror_db == "" else mirror_db,
            )
        finally:
            conn.close()


@pytest.fixture
def verifier(world: World) -> Iterator[Verifier]:
    w, admin = world, world.admin()
    tag = w.s.tag
    stmts = _scoped(
        "\n".join(mirror.grant_statements()), tag, mirror.TARGET_DATABASE, w.s.mirror_db
    )
    stmts += _scoped(rv.grants_sql(), tag, "openbb_portfolio", w.s.core_db)
    for stmt in stmts:
        _exec(admin, stmt)
    # one user holding exactly the three read roles (and nothing else)
    user = (f"{tag}_u_verifier", uuid.uuid4().hex)
    _exec(admin, f"CREATE USER '{user[0]}'@'%' IDENTIFIED BY '{user[1]}'")
    w.s.users.append(user[0])
    for role in ("reader", "mirror_reader", "generation_verifier"):
        _exec(admin, f"GRANT '{tag}_pdp_{role}' TO '{user[0]}'@'%'")
    _exec(admin, f"SET DEFAULT ROLE ALL TO '{user[0]}'@'%'")
    # the mirror account behind the canonical account (binding + remote id)
    _exec(
        admin,
        "INSERT INTO account_source_links (id, owner_id, account_id, source_kind,"
        " binding_id, remote_account_id, source_key, link_state, effective_from,"
        " active_marker) VALUES (%s,%s,%s,'snaptrade',%s,%s,%s,'included',NOW(6),1)",
        (
            _uid(),
            w.owner,
            w.account,
            w.binding,
            REMOTE,
            f"snaptrade:{w.binding}:{REMOTE}",
        ),
    )
    for i, inst in enumerate(w.inst):
        _exec(
            admin,
            "INSERT INTO instrument_source_aliases (id, owner_id, instrument_id,"
            " source_kind, source_key, active_marker) VALUES"
            " (%s,%s,%s,'snaptrade',%s,1)",
            (_uid(), w.owner, inst, f"snaptrade:rid-{i}"),
        )
    try:
        yield Verifier(w, user)
    finally:
        for stmt in stmts:
            if stmt.startswith("CREATE ROLE"):
                roles = stmt.split("EXISTS", 1)[1].strip().rstrip(";")
                _exec(admin, f"DROP ROLE IF EXISTS {roles}")
        admin.close()


def _seed_batch(w: World, c: sp.SnapshotCandidate, batch: str, resource: str) -> None:
    """Seed a committed mirror batch whose typed rows are the candidate's rows."""
    db, conn = w.s.mirror_db, w.s.admin()
    run = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_sync_runs (id, binding_id, consent_policy_id,"
        " policy_epoch, requested_by, scope, state, attempts, counters, queued_at)"
        " VALUES (%s,%s,%s,1,'owner','{}','queued',0,'{}',NOW(6))",
        (run, w.binding, _uid()),
    )
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_snapshot_batches (id, binding_id,"
        " remote_account_id, resource, sync_run_id, retrieved_at,"
        " completion_state, page_count, row_count, schema_version, adapter_version)"
        " VALUES (%s,%s,%s,%s,%s,NOW(6),'open',0,0,'v1',%s)",
        (batch, w.binding, REMOTE, resource, run, c.adapter_version),
    )
    if c.resource == "positions":
        for p in c.positions:
            rid = f"rid-{w.inst.index(p.instrument_id)}"
            _exec(
                conn,
                f"INSERT INTO `{db}`.source_position_snapshots (batch_id,"
                " remote_instrument_id, position_discriminator, units, units_state,"
                " price, price_state, cost_basis_reported, cost_basis_reported_state,"
                " cost_basis_semantics, currency, cash_equivalent, absent_fields)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'total',%s,NULL,'[]')",
                (
                    batch,
                    rid,
                    p.position_discriminator,
                    p.units.value,
                    p.units.state.value,
                    p.price.value,
                    p.price.state.value,
                    p.cost_basis_total.value,
                    p.cost_basis_total.state.value,
                    p.currency,
                ),
            )
    else:
        for b in c.balances:
            _exec(
                conn,
                f"INSERT INTO `{db}`.source_balance_snapshots (batch_id, component,"
                " currency, amount, amount_state) VALUES (%s,%s,%s,%s,%s)",
                (batch, b.component, b.currency, b.amount.value, b.amount.state.value),
            )
    _exec(
        conn,
        f"UPDATE `{db}`.source_snapshot_batches SET completion_state=%s,"
        " row_count=%s, page_count=1, content_sha256=REPEAT('a',64),"
        " committed_at=NOW(6) WHERE id=%s",
        (c.completeness, len(c.rows), batch),
    )
    conn.close()


def _positions(w: World, batch: str, **kw) -> sp.SnapshotCandidate:
    a, b, _c = w.inst
    rows = [
        sl.pos(a, "0.000000000001", "123456789012.12345678", sl.val("100.5")),
        sl.pos(b, "10", "0"),
        sl.pos(b, "2.5", "7", sl.val("5"), disc="lot2"),
    ]
    return sl.cand(w, rows, source_ref=f"batch:{batch}", **kw)


def _tamper(w: World, table: str, sql: str, args) -> None:
    """Simulate storage-level tampering: drop the immutability trigger, update."""
    admin = w.admin()
    _exec(admin, f"DROP TRIGGER IF EXISTS trg_{table}_bu")
    _exec(admin, sql, args)
    admin.close()


def test_live_published_generations_rebuild_and_match(verifier: Verifier):
    v, w = verifier, verifier.w
    batch = _uid()
    c = _positions(w, batch)
    _seed_batch(w, c, batch, "positions_all")
    r1 = w.publish(c)
    assert r1.outcome == sp.OUTCOME_PUBLISHED
    out = v.verify("positions", 1)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    assert out.checks["mirror_rebuild.candidate_sha256"] == rv.OK
    assert out.checks["decision.owner_review_sha256"] == rv.OK
    assert out.rows == 3 and out.generation_id == r1.generation_id
    assert v.verify("positions", r1.generation_id).status == rv.STATUS_MATCH
    skipped = v.verify("positions", 1, mirror_db=None)
    assert skipped.status == rv.STATUS_MATCH_WITHOUT_MIRROR, skipped.as_dict()

    # a newer complete-empty generation and a balances generation
    empty_batch = _uid()
    empty = sl.cand(
        w, [], as_of=sl.T0 + timedelta(days=1), source_ref=f"batch:{empty_batch}"
    )
    _seed_batch(w, empty, empty_batch, "positions_all")
    assert w.publish(empty).generation_no == 2
    assert v.verify("positions", 2).status == rv.STATUS_MATCH
    assert v.verify("positions", 1).status == rv.STATUS_MATCH  # superseded, kept
    bal_batch = _uid()
    bal = sl.cand(
        w,
        [],
        resource="balances",
        completeness="complete",
        positions=(),
        balances=(
            sp.BalanceRow("cash", "USD", sl.val("100.5")),
            sp.BalanceRow("net_value", "USD", sl.val("123456789012.12345678")),
        ),
        source_ref=f"batch:{bal_batch}",
    )
    _seed_batch(w, bal, bal_batch, "balances_v2")
    w.publish(bal)
    out = v.verify("balances", 1)
    assert out.status == rv.STATUS_MATCH, out.as_dict()
    # a CSV generation has no mirror batch, but the account is SnapTrade-linked,
    # so it is never a plain match; an activity checkpoint rebuilds per revision
    w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[2], "1", "1")],
            as_of=sl.T0 + timedelta(days=2),
            source_kind="csv_import",
            source_ref="csv:live",
        )
    )
    csv = v.verify("positions", 3)
    assert csv.status == rv.STATUS_MATCH_WITHOUT_MIRROR, csv.as_dict()
    assert csv.checks["mirror"] == rv.NOT_CHECKED
    act = al.publish(w, al.cand(w, [al.row(w)], ref=f"batch:{_uid()}"))
    assert act.outcome == "published"
    acts = v.verify("activities", 1)
    assert acts.status == rv.STATUS_MATCH_WITHOUT_MIRROR, acts.as_dict()
    assert acts.checks["revisions.content_sha256"] == rv.OK
    # output carries no amounts or account ids
    text = json.dumps(out.as_dict()) + json.dumps(acts.as_dict())
    for secret in (w.account, "123456789012", "100.5", REMOTE, *w.inst):
        assert secret not in text
    # the verifier user cannot write anything
    conn = v.conn()
    _rejected(
        conn,
        "UPDATE canonical_generations SET effective_marker = NULL",
        code=(1142, 1143),
    )
    _rejected(conn, "DELETE FROM ingest_receipts", code=(1142, 1143))
    conn.close()


def test_live_tampered_fact_and_missing_mirror_evidence(verifier: Verifier):
    v, w = verifier, verifier.w
    batch = _uid()
    c = _positions(w, batch)
    _seed_batch(w, c, batch, "positions_all")
    r1 = w.publish(c)
    # a mirror batch past retention: canonical evidence still matches
    gone = sl.cand(
        w,
        [sl.pos(w.inst[0], "3", "3")],
        as_of=sl.T0 + timedelta(days=1),
        source_ref=f"batch:{_uid()}",
    )
    w.publish(gone)
    out = v.verify("positions", 2)
    assert out.status == rv.STATUS_EVIDENCE_MISSING, out.as_dict()
    assert out.checks["mirror"] == rv.MISSING
    assert out.checks["receipt.candidate_sha256"] == rv.OK
    # tamper one stored unit count of generation 1
    _tamper(
        w,
        "position_snapshots",
        "UPDATE position_snapshots SET units = 11 WHERE snapshot_id = %s"
        " AND position_discriminator = 'lot2'",
        (r1.snapshot_id,),
    )
    out = v.verify("positions", 1)
    assert out.status == rv.STATUS_MISMATCH
    assert {"receipt.candidate_sha256", "snapshot.candidate_sha256"} <= set(
        out.mismatches
    )
    assert out.checks["mirror_rebuild.candidate_sha256"] == rv.OK
    assert out.field_mismatches == {"units": 1}


def test_live_erased_generation_answers_erased(verifier: Verifier):
    v, w = verifier, verifier.w
    csv = w.publish(
        sl.cand(
            w, [sl.pos(w.inst[0], "1", "1")], source_kind="csv_import", source_ref="c1"
        )
    )
    batch = _uid()
    c = _positions(w, batch, as_of=sl.T0 + timedelta(days=1))
    _seed_batch(w, c, batch, "positions_all")
    snap = w.publish(c)
    assert v.verify("positions", 2).status == rv.STATUS_MATCH
    assert _erase(w, control_for(w), _store(w))["status"] == "erased"
    out = v.verify("positions", 2)
    assert out.status == rv.STATUS_ERASED, out.as_dict()
    assert v.verify("positions", snap.generation_id).status == rv.STATUS_ERASED
    # nothing of this resource was ever published, so nothing was erased
    assert v.verify("balances", 1).status == rv.STATUS_NOT_FOUND
    # an unrelated account of the same owner is not claimed erased
    other = v.verify("positions", 2, account=_uid())
    assert other.status == rv.STATUS_NOT_FOUND and other.erasure_possible
    # the CSV generation is untouched by the erasure and still rebuilds (its
    # account keeps the SnapTrade link, so never a plain match)
    kept = v.verify("positions", csv.generation_id)
    assert kept.status == rv.STATUS_MATCH_WITHOUT_MIRROR, kept.as_dict()

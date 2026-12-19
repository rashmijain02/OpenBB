"""Opt-in live test: FS-039 local erasure on MySQL 8.4 (#1580).

Publishes synthetic SnapTrade and CSV data, seeds the source mirror for the
binding, disconnects, then previews and confirms an erasure as the owner. The
store runs as a user holding only ``pdp_eraser`` (the emitted grants); the
control plane as ``pdp_owner_control``; the publishers as ``pdp_publisher``.
Same gating as ``test_ddl_live_smoke.py``: a THROWAWAY loopback server, never
port 3306, scratch schemas dropped afterwards. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S106,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    erasure as er,
    erasure_ledger as el,
)
from portfolio_utils.portfolio_db.erasure_mysql import MySqlErasureStore
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.snaptrade_cache import (
    migrate_mirror_erasure as mme,
    migrate_source_mirror as base,
)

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
from .test_publish_fence_live import control_for, refused
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration


def _mirror_grants(w: World) -> None:
    admin = w.s.admin()
    for stmt in _scoped(
        "\n".join(mme.grant_statements("tables")),
        w.s.tag,
        base.TARGET_DATABASE,
        w.s.mirror_db,
    ):
        _exec(admin, stmt)
    admin.close()


def _store(w: World) -> MySqlErasureStore:
    _mirror_grants(w)
    admin = w.s.admin()
    user = _user_for(admin, w.s.cfg, w.s.tag, "eraser")
    admin.close()
    w.s.users.append(user[0])

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *user)
        conn.autocommit(False)
        return conn

    store = MySqlErasureStore(connect=connect)
    store.database = w.s.core_db  # scratch schema (the guard still checks it)
    store.mirror = w.s.mirror_db
    store.user = user  # type: ignore[attr-defined]  # for direct-delete probes
    return store


def _seed_mirror(w: World, binding: str) -> dict[str, object]:
    db, conn = w.s.mirror_db, w.s.admin()
    run, batch = _uid(), _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_sync_runs (id, binding_id, consent_policy_id,"
        " policy_epoch, requested_by, scope, state, attempts, counters, queued_at)"
        " VALUES (%s,%s,%s,1,'owner','{}','queued',0,'{}',NOW(6))",
        (run, binding, _uid()),
    )
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_snapshot_batches (id, binding_id,"
        " remote_account_id, resource, sync_run_id, retrieved_at,"
        " completion_state, page_count, row_count, schema_version, adapter_version)"
        " VALUES (%s,%s,'acct-1','positions_all',%s,NOW(6),'open',0,0,'v1','a1')",
        (batch, binding, run),
    )
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_position_snapshots (batch_id,"
        " remote_instrument_id, units, units_state, price, price_state,"
        " cost_basis_reported, cost_basis_reported_state, cost_basis_semantics,"
        " currency, absent_fields) VALUES (%s,'ins-1',1.5,'value',2.5,'value',NULL,"
        "'absent','unknown','USD','[]')",
        (batch,),
    )
    cur = _exec(
        conn,
        f"INSERT INTO `{db}`.source_payloads (content_hmac, key_id, ciphertext,"
        " media_type, schema_version, operation, request_params, byte_length)"
        " VALUES (%s,'k1',x'00','application/json','v1','op','{}',1)",
        (uuid.uuid4().hex * 2,),
    )
    payload = cur.lastrowid
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_payload_observations (payload_id, sync_run_id,"
        " batch_id, page_locator, observed_at) VALUES (%s,%s,%s,'p1',NOW(6))",
        (payload, run, batch),
    )
    _exec(
        conn,
        f"UPDATE `{db}`.source_snapshot_batches SET completion_state='complete',"
        " row_count=1, page_count=1, content_sha256=REPEAT('a',64),"
        " committed_at=NOW(6) WHERE id=%s",
        (batch,),
    )
    conn.close()
    return {"run": run, "batch": batch, "payload": payload}


def _mcount(w: World, table: str, where: str = "1=1", args=()) -> int:
    conn = w.s.admin()
    n = _exec(
        conn, f"SELECT COUNT(*) FROM `{w.s.mirror_db}`.{table} WHERE {where}", args
    ).fetchone()[0]
    conn.close()
    return int(n)


def test_preview_confirm_erases_snaptrade_only_and_fences(world: World):
    w = world
    control = control_for(w)
    csv = w.publish(sl.cand(w, [sl.pos(w.inst[0], "1", "1")], source_kind="csv_import"))
    snap = w.publish(
        sl.cand(w, [sl.pos(w.inst[1], "2", "2")], as_of=sl.T0 + timedelta(days=1))
    )
    assert [g[0] for g in w.effective()] == [snap.generation_id]
    act = al.publish(
        w, al.cand(w, [al.row(w, key="snaptrade:bind1:acct1:k0001")], ref="batch:1")
    )
    assert act.outcome == "published"
    ids = _seed_mirror(w, w.binding)
    other = _seed_mirror(w, _uid())  # another binding's evidence stays
    epoch = control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, _store(w), el.ledger_from_env())

    out = service.preview(w.owner, "snaptrade", "owner")
    prev = out["preview"]
    assert prev["derived"]["account_snapshots"] == 1
    assert prev["derived"]["canonical_generations"] == 2  # positions + activities
    assert prev["derived"]["activity_revisions"] >= 1
    assert prev["evidence"]["source_position_snapshots"] == 1
    assert prev["evidence"]["source_payloads"] == 1
    assert prev["preserved"]["counts"]["account_snapshots"] == 1  # the CSV one
    assert [a["account_id"] for a in prev["accounts"]] == [w.account]
    assert [a["label"] for a in prev["accounts"]] == ["Brokerage ...0001"]  # masked
    assert w.count("account_snapshots") == 2  # preview changed nothing

    res = service.confirm(
        w.owner,
        "snaptrade",
        "owner",
        out["preview_sha256"],
        out["confirm_token"],
        "erase",
    )
    assert res["status"] == "erased", res
    # canonical: only CSV left, and its generation is effective again
    admin = w.admin()
    kinds = _exec(admin, "SELECT source_kind FROM account_snapshots").fetchall()
    assert kinds == (("csv_import",),)
    assert [g[0] for g in w.effective()] == [csv.generation_id]
    assert w.count("activity_revisions") == 0 and w.count("activities") == 0
    statuses = {
        r[0]: r[1]
        for r in _exec(
            admin, "SELECT source_kind, status FROM ingest_receipts"
        ).fetchall()
    }
    assert statuses["snaptrade"] == "erased" and statuses["csv_import"] != "erased"
    tomb = _exec(
        admin, "SELECT binding_id, preview_sha256 FROM erasure_tombstones"
    ).fetchall()
    assert tomb == ((w.binding, out["preview_sha256"]),)
    # tombstones are permanent
    _rejected(admin, "DELETE FROM erasure_tombstones", code=1644)
    _rejected(admin, "UPDATE erasure_tombstones SET provider='x'", code=1644)
    admin.close()
    # mirror: this binding's evidence gone, payload shredded, the other kept
    assert _mcount(w, "source_sync_runs", "binding_id=%s", (w.binding,)) == 0
    assert _mcount(w, "source_snapshot_batches", "id=%s", (ids["batch"],)) == 0
    assert (
        _mcount(
            w,
            "source_payloads",
            "id=%s AND erased_at IS NOT NULL AND LENGTH(ciphertext)=0",
            (ids["payload"],),
        )
        == 1
    )
    assert _mcount(w, "source_snapshot_batches", "id=%s", (other["batch"],)) == 1
    assert _mcount(w, "source_position_snapshots") == 1
    # the sync writer cannot resurrect evidence for the erased binding
    conn = w.s.admin()
    assert "erased" in _rejected(
        conn,
        f"INSERT INTO `{w.s.mirror_db}`.source_sync_runs (id, binding_id,"
        " consent_policy_id, policy_epoch, requested_by, scope, state, attempts,"
        " counters, queued_at) VALUES (%s,%s,%s,1,'owner','{}','queued',0,'{}',"
        "NOW(6))",
        (_uid(), w.binding, _uid()),
        code=1644,
    )
    # other bindings' committed evidence is still frozen
    assert "frozen" in _rejected(
        conn,
        f"DELETE FROM `{w.s.mirror_db}`.source_position_snapshots",
        code=1644,
    )
    conn.close()
    # publishers refuse SnapTrade for the erased connector; CSV still publishes
    now = control.current_epoch(w.owner)
    assert now > epoch
    assert (
        refused(
            lambda: w.publish(
                sl.cand(
                    w,
                    [sl.pos(w.inst[2], "3", "3")],
                    as_of=sl.T0 + timedelta(days=5),
                    epoch=now,
                )
            )
        )
        == "connector_erased"
    )
    c = sl.cand(
        w,
        [sl.pos(w.inst[2], "3", "3")],
        as_of=sl.T0 + timedelta(days=6),
        epoch=now,
        source_kind="csv_import",
    )
    assert w.publish(c).outcome == sp.OUTCOME_PUBLISHED
    # erased binding cannot be reconnected
    with pytest.raises(cc.ControlError):
        control.reconnect(w.owner, "snaptrade", "fresh-key-ref")


def test_restore_without_tombstone_keeps_the_fence_closed(world: World, tmp_path):
    """A DB restored from before the erasure lacks the tombstone: fail closed."""
    w = world
    ledger_path = Path(os.environ[el.LEDGER_ENV])
    ledger = el.TombstoneLedger(ledger_path)
    ledger.append(
        cc.Tombstone(
            _uid(),
            w.owner,
            "snaptrade",
            w.binding,
            "0" * 64,
            "1" * 64,
            sl.T0,
        )
    )
    with pytest.raises(sp.PublishRefused) as info:
        w.publish(sl.cand(w, [sl.pos(w.inst[0], "1", "1")]))
    assert info.value.code == "restore_fence_closed"
    csv = sl.cand(w, [sl.pos(w.inst[0], "1", "1")], source_kind="csv_import")
    assert w.publish(csv).outcome == sp.OUTCOME_PUBLISHED


def test_mirror_erasure_applied_as_migrator_lets_only_the_eraser_delete(
    schemas, monkeypatch
):
    """Production sequence: both mirror migrations as pdp_migrator (the trigger
    definer), the definer locked, then the eraser removes one erased binding's
    committed evidence while every other binding stays frozen.
    """
    from .test_ddl_live_smoke import _apply_env, _run_mirror  # noqa: PLC0415

    _apply_env(monkeypatch, schemas.cfg, schemas.mirror_db, schemas.core_db)
    admin = schemas.admin()
    tag, db = schemas.tag, schemas.mirror_db

    def scoped(module, phase: str) -> list[str]:
        text = "\n".join(module.grant_statements(phase))
        return _scoped(text, tag, base.TARGET_DATABASE, db)

    roles = [
        r.strip()
        for module in (base, mme)
        for st in scoped(module, "roles")
        if st.startswith("CREATE ROLE")
        for r in st.split("EXISTS", 1)[1].rstrip(";").split(",")
    ]
    users: list[str] = []
    try:
        _exec(admin, "SET GLOBAL log_bin_trust_function_creators = 1")
        for module in (base, mme):
            for stmt in scoped(module, "roles"):
                _exec(admin, stmt)
        migrator = _user_for(admin, schemas.cfg, tag, "migrator")
        users.append(migrator[0])
        assert _run_mirror(schemas, *migrator) == 0
        assert _run_mirror(schemas, *migrator, module=mme) == 0
        for module in (base, mme):
            for stmt in scoped(module, "tables"):
                _exec(admin, stmt)
        _exec(admin, f"ALTER USER '{migrator[0]}'@'%' ACCOUNT LOCK")
        w = World(schemas, "", "", [], ("", ""), ("", ""))
        erased, kept = _uid(), _uid()
        ids = _seed_mirror(w, erased)
        other = _seed_mirror(w, kept)
        name, pw = _user_for(admin, schemas.cfg, tag, "eraser")
        users.append(name)
        eraser = _connect(schemas.cfg, db, user=name, password=pw)
        # nothing is erasable before the binding is marked erased
        assert "frozen" in _rejected(
            eraser,
            f"DELETE FROM `{db}`.source_position_snapshots WHERE batch_id=%s",
            (ids["batch"],),
            code=1644,
        )
        _exec(
            eraser,
            f"INSERT INTO `{db}`.{mme.ERASURES} (binding_id, tombstone_id,"
            " erased_at) VALUES (%s,%s,NOW(6))",
            (erased, _uid()),
        )
        _exec(
            eraser,
            f"UPDATE `{db}`.source_payloads SET ciphertext='', erased_at=NOW(6)"
            " WHERE erased_at IS NULL AND id=%s",
            (ids["payload"],),
        )
        _exec(
            eraser,
            f"DELETE FROM `{db}`.source_position_snapshots WHERE batch_id=%s",
            (ids["batch"],),
        )
        _exec(
            eraser,
            f"DELETE FROM `{db}`.source_payload_observations WHERE sync_run_id=%s",
            (ids["run"],),
        )
        _exec(
            eraser,
            f"DELETE FROM `{db}`.source_snapshot_batches WHERE id=%s",
            (ids["batch"],),
        )
        _exec(eraser, f"DELETE FROM `{db}`.source_sync_runs WHERE id=%s", (ids["run"],))
        # the kept binding's committed evidence is still frozen for the eraser
        assert "frozen" in _rejected(
            eraser,
            f"DELETE FROM `{db}`.source_position_snapshots WHERE batch_id=%s",
            (other["batch"],),
            code=1644,
        )
        assert "append-only" in _rejected(
            eraser,
            f"DELETE FROM `{db}`.source_sync_runs WHERE id=%s",
            (other["run"],),
            code=1644,
        )
        # payload rows are never deleted, and the eraser reads no ciphertext
        _rejected(eraser, f"DELETE FROM `{db}`.source_payloads", code=(1142, 1644))
        _rejected(
            eraser, f"SELECT ciphertext FROM `{db}`.source_payloads", code=(1142, 1143)
        )
        eraser.close()
        # an erased binding takes no new rows, whoever writes them
        assert "erased" in _rejected(
            admin,
            f"INSERT INTO `{db}`.source_sync_runs (id, binding_id,"
            " consent_policy_id, policy_epoch, requested_by, scope, state, attempts,"
            " counters, queued_at) VALUES (%s,%s,%s,1,'owner','{}','queued',0,'{}',"
            "NOW(6))",
            (_uid(), erased, _uid()),
            code=1644,
        )
        # sync writer holds no DELETE at all
        name, pw = _user_for(admin, schemas.cfg, tag, "sync_writer")
        users.append(name)
        writer = _connect(schemas.cfg, db, user=name, password=pw)
        _rejected(writer, f"DELETE FROM `{db}`.source_sync_runs", code=1142)
        writer.close()
    finally:
        for user in users:
            _exec(admin, f"DROP USER IF EXISTS '{user}'@'%'")
        for role in dict.fromkeys(roles):
            _exec(admin, f"DROP ROLE IF EXISTS {role}")
        admin.close()


class _FailOnce:
    """The real MySQL store, failing once before it starts (a crash)."""

    def __init__(self, store: MySqlErasureStore) -> None:
        self.store, self.failed = store, False

    def scope(self, *args):
        return self.store.scope(*args)

    def apply(self, tombstone, chain):
        if not self.failed:
            self.failed = True
            raise RuntimeError("simulated crash")
        return self.store.apply(tombstone, chain)


def test_retry_after_incomplete_reapplies_the_first_tombstone(world: World):
    """#1580 review (HIGH) on MySQL: UNIQUE (owner, binding) would make a second
    tombstone block the first forever; the retry is refused and the operator
    CLI re-applies the ledger's tombstone, which opens the fence.
    """
    w = world
    control = control_for(w)
    w.publish(sl.cand(w, [sl.pos(w.inst[1], "2", "2")]))
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    store = _store(w)
    flaky = _FailOnce(store)
    service = er.ErasureService(control, flaky, el.ledger_from_env())
    out = service.preview(w.owner, "snaptrade", "owner")
    args = (out["preview_sha256"], out["confirm_token"], "erase")
    res = service.confirm(w.owner, "snaptrade", "owner", *args)
    assert res["status"] == "incomplete"
    assert w.count("erasure_tombstones") == 0 and w.count("account_snapshots") == 1
    for attempt in (
        lambda: service.preview(w.owner, "snaptrade", "owner"),
        lambda: service.confirm(w.owner, "snaptrade", "owner", *args),
    ):
        with pytest.raises(er.ErasureRefused) as info:
            attempt()
        assert info.value.reason == "erasure_pending"
    ledger = el.ledger_from_env()
    assert len(ledger.entries()) == 1
    now = control.current_epoch(w.owner)
    c = sl.cand(w, [sl.pos(w.inst[2], "1", "1")], epoch=now)
    assert refused(lambda: w.publish(c)) == "restore_fence_closed"
    lines: list[str] = []
    assert (
        el.main(
            ["--owner", w.owner, "--reapply"],
            repo=control.repo,
            store=store,
            out=lines.append,
            environ={"IMPORT_WIZARD_OWNER_ID": w.owner},
        )
        == 0
    )
    assert w.count("erasure_tombstones") == 0  # dry run
    code = el.main(
        ["--owner", w.owner, "--reapply", "--apply"],
        repo=control.repo,
        store=store,
        out=lines.append,
        environ={"IMPORT_WIZARD_OWNER_ID": w.owner},
    )
    assert code == 0, lines
    tomb = _exec(w.admin(), "SELECT id FROM erasure_tombstones").fetchall()
    assert tomb == ((ledger.entries()[0].id,),)
    assert w.count("account_snapshots") == 0
    now = control.current_epoch(w.owner)
    c = sl.cand(w, [sl.pos(w.inst[2], "1", "1")], epoch=now)
    # fence open again: the refusal is now the erased binding, not the restore
    assert refused(lambda: w.publish(c)) == "connector_erased"


def test_eraser_cannot_delete_csv_rows_and_erasure_keeps_csv_legacy(world: World):
    """#1580 review: delete guards refuse every non-SnapTrade row, even for the
    eraser, while a SnapTrade erasure next to csv_legacy facts still works.
    """
    w = world
    control = control_for(w)
    admin = w.admin()
    # csv_legacy facts as the legacy importer leaves them (the publisher does
    # not take csv_legacy): a snapshot with a balance row
    legacy = _uid()
    _exec(
        admin,
        "INSERT INTO account_snapshots (id, owner_id, account_id, resource,"
        " source_kind, valid_as_of, observed_at, completeness, row_count,"
        " candidate_sha256, source_ref) VALUES (%s,%s,%s,'balances','csv_legacy',"
        " NOW(6), NOW(6), 'complete', 1, SHA2(%s, 256), 'legacy:1')",
        (legacy, w.owner, w.account, legacy),
    )
    _exec(
        admin,
        "INSERT INTO balances (owner_id, snapshot_id, component, currency, amount,"
        " amount_state, sign_convention) VALUES (%s,%s,'cash','USD',5,'value',"
        "'asset_positive')",
        (w.owner, legacy),
    )
    csv = w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[0], "1", "1")],
            as_of=sl.T0 + timedelta(days=1),
            source_kind="csv_import",
        )
    )
    snap = w.publish(
        sl.cand(w, [sl.pos(w.inst[1], "2", "2")], as_of=sl.T0 + timedelta(days=2))
    )
    assert [g[0] for g in w.effective()] == [snap.generation_id]
    act = al.cand(w, [al.row(w, key="snaptrade:bind1:acct1:k0001")], ref="batch:1")
    assert al.publish(w, act).outcome == "published"
    receipts = dict(
        _exec(admin, "SELECT source_kind, id FROM ingest_receipts").fetchall()
    )
    for kind in ("csv_legacy", "csv_import", "snaptrade"):
        _exec(
            admin,
            "INSERT INTO source_lineage (owner_id, canonical_table, canonical_ref,"
            " source_kind, source_ref, receipt_id) VALUES (%s,'account_snapshots',"
            "%s,%s,'ref',%s)",
            (
                w.owner,
                legacy,
                kind,
                receipts["snaptrade" if kind == "snaptrade" else "csv_import"],
            ),
        )
    store = _store(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    for sql, args in (
        ("DELETE FROM balances WHERE snapshot_id=%s", (legacy,)),
        ("DELETE FROM account_snapshots WHERE id=%s", (legacy,)),
        ("DELETE FROM position_snapshots WHERE snapshot_id=%s", (csv.snapshot_id,)),
        ("DELETE FROM canonical_generations WHERE id=%s", (csv.generation_id,)),
        ("DELETE FROM account_snapshots WHERE source_kind='csv_import'", ()),
        ("DELETE FROM source_lineage WHERE source_kind<>'snaptrade'", ()),
    ):
        assert "only SnapTrade-derived rows" in _rejected(eraser, sql, args, code=1644)
    eraser.close()
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, store, el.ledger_from_env())
    out = service.preview(w.owner, "snaptrade", "owner")
    res = service.confirm(
        w.owner,
        "snaptrade",
        "owner",
        out["preview_sha256"],
        out["confirm_token"],
        "erase",
    )
    assert res["status"] == "erased", res
    kinds = sorted(
        r[0]
        for r in _exec(
            w.admin(), "SELECT source_kind FROM account_snapshots"
        ).fetchall()
    )
    assert kinds == ["csv_import", "csv_legacy"]
    assert w.count("position_snapshots") == 1 and w.count("balances") == 1
    lineage = _exec(w.admin(), "SELECT source_kind FROM source_lineage").fetchall()
    left = [r[0] for r in lineage]
    assert "snaptrade" not in left and {"csv_import", "csv_legacy"} <= set(left)
    # the newest remaining (CSV) generation is effective again
    assert [g[0] for g in w.effective()] == [csv.generation_id]
    assert w.count("activities") == 0


# ---- #1637 erasure hardening ------------------------------------------------------


def test_eraser_needs_a_snaptrade_link_to_delete_an_activity(world: World):
    """#1637: an activity with no source link at all was deletable by the
    eraser (the #1580 guards only refused while a non-SnapTrade link remained).
    Its transfer links and privacy rows were deletable too. Not any more, and a
    SnapTrade erasure next to it still works.
    """
    w = world
    control = control_for(w)
    snap = al.publish(
        w, al.cand(w, [al.row(w, key="snaptrade:bind1:acct1:k0001")], ref="batch:1")
    )
    assert snap.outcome == "published"
    admin = w.admin()
    bare = _uid()  # no source link of any kind
    _exec(
        admin,
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date) VALUES (%s,%s,%s,'buy','2026-01-02')",
        (bare, w.owner, w.account),
    )
    link = _uid()
    _exec(
        admin,
        "INSERT INTO transfer_links (id, owner_id, out_activity_id, state,"
        " evidence) VALUES (%s,%s,%s,'unmatched','{}')",
        (link, w.owner, bare),
    )
    _exec(
        admin,
        "INSERT INTO privacy_classifications (owner_id, subject_table, subject_ref,"
        " assigned_at) VALUES (%s,'activities',%s,NOW(6))",
        (w.owner, bare),
    )
    # a second bare activity with NO child rows: no FK (1451) can refuse its
    # delete, so only the guard (SIGNAL 45000, error 1644) stands in the way
    lone = _uid()
    _exec(
        admin,
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date) VALUES (%s,%s,%s,'buy','2026-01-03')",
        (lone, w.owner, w.account),
    )
    store = _store(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    assert "only SnapTrade" in _rejected(
        eraser, "DELETE FROM activities WHERE id=%s", (lone,), code=1644
    )
    for sql, args in (
        ("DELETE FROM privacy_classifications WHERE subject_ref=%s", (bare,)),
        ("DELETE FROM transfer_links WHERE id=%s", (link,)),
        ("DELETE FROM activities WHERE id=%s", (bare,)),
        (
            "INSERT INTO erasure_activity_marks (id, owner_id, activity_id)"
            " VALUES (%s,%s,%s)",
            (_uid(), w.owner, bare),
        ),
    ):
        assert "only SnapTrade" in _rejected(eraser, sql, args, code=1644), sql
    # the eraser cannot remove or rewrite marks or anchors either
    _rejected(eraser, "DELETE FROM erasure_activity_marks", code=1142)
    _rejected(eraser, "DELETE FROM erasure_ledger_anchors", code=1142)
    eraser.close()
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, store, el.ledger_from_env())
    out = service.preview(w.owner, "snaptrade", "owner")
    res = service.confirm(
        w.owner,
        "snaptrade",
        "owner",
        out["preview_sha256"],
        out["confirm_token"],
        "erase",
    )
    assert res["status"] == "erased", res
    assert res["erased"]["activities"] >= 1
    left = {r[0] for r in _exec(w.admin(), "SELECT id FROM activities").fetchall()}
    assert left == {bare, lone}  # only the link-less activities are left
    assert w.count("transfer_links") == 1 and w.count("privacy_classifications") == 1
    assert w.count("erasure_activity_marks") == 0  # cascaded with the activities


def _ledger_tamper(path: Path, kind: str, older: Path) -> None:
    if kind == "truncated":
        path.write_text(path.read_text().splitlines()[0] + "\n")
    elif kind == "rolled_back":
        shutil.copyfile(older, path)
    else:  # replaced: another valid ledger of the same length
        path.unlink()
        forged = el.TombstoneLedger.create(path)
        for n in (1, 2):
            forged.append(
                cc.Tombstone(
                    _uid(), _uid(), "snaptrade", _uid(), "0" * 64, "1" * 64, sl.T0
                )
            )
    el.TombstoneLedger(path).entries()  # the chain alone still verifies


def test_ledger_tail_anchor_detects_truncation_rollback_and_replacement(
    world: World, tmp_path
):
    """#1637: every fence compares the ledger file with the DB anchor."""
    w = world
    control = control_for(w)
    w.publish(sl.cand(w, [sl.pos(w.inst[1], "2", "2")]))
    ledger = el.ledger_from_env()
    other = cc.Tombstone(_uid(), _uid(), "snaptrade", _uid(), "0" * 64, "1" * 64, sl.T0)
    ledger.append(other)  # another owner's earlier erasure
    older = tmp_path / "older.ledger"
    shutil.copyfile(ledger.path, older)
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, _store(w), ledger)
    out = service.preview(w.owner, "snaptrade", "owner")
    args = (out["preview_sha256"], out["confirm_token"], "erase")
    assert service.confirm(w.owner, "snaptrade", "owner", *args)["status"] == "erased"
    chain = ledger.chain()
    admin = w.admin()
    row = _exec(
        admin,
        "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors"
        " WHERE owner_id=%s",
        (w.owner,),
    ).fetchall()
    assert row == ((2, chain[2]),)  # written in the erasure transaction
    assert control.repo.ledger_anchor(w.owner) == cc.LedgerAnchor(2, chain[2])
    # the anchor only moves forward and is never removed, whoever asks
    assert "only moves forward" in _rejected(
        admin, "UPDATE erasure_ledger_anchors SET entry_count = 1", code=1644
    )
    assert "only moves forward" in _rejected(
        admin,
        "UPDATE erasure_ledger_anchors SET tail_sha256 = REPEAT('f', 64)",
        code=1644,
    )
    _rejected(admin, "DELETE FROM erasure_ledger_anchors", code=1644)
    good = tmp_path / "good.ledger"
    shutil.copyfile(ledger.path, good)
    now = control.current_epoch(w.owner)

    def snap_candidate():
        return sl.cand(
            w, [sl.pos(w.inst[2], "1", "1")], as_of=sl.T0 + timedelta(days=3), epoch=now
        )

    def gate() -> str | None:
        return el.connector_refusal(
            ledger, control.repo, w.owner, "snaptrade", _uid(), "fresh-key"
        )

    # intact ledger: the only refusal is the erased connector (owner decision)
    assert refused(lambda: w.publish(snap_candidate())) == "connector_erased"
    assert gate() is None
    for kind, code in (
        ("truncated", "ledger_truncated"),
        ("rolled_back", "ledger_truncated"),
        ("replaced", "ledger_replaced"),
    ):
        shutil.copyfile(good, ledger.path)
        _ledger_tamper(ledger.path, kind, older)
        assert refused(lambda: w.publish(snap_candidate())) == code, kind
        assert gate() == code, kind
        lines: list[str] = []
        assert (
            el.main(
                ["--owner", w.owner],
                repo=control.repo,
                out=lines.append,
                environ={"IMPORT_WIZARD_OWNER_ID": w.owner},
            )
            == 2
        ), kind
        assert lines == [json.dumps({"refused": code})], kind
    # CSV is never fenced by the connector ledger
    csv = sl.cand(
        w,
        [sl.pos(w.inst[2], "1", "1")],
        as_of=sl.T0 + timedelta(days=4),
        epoch=now,
        source_kind="csv_import",
    )
    assert w.publish(csv).outcome == sp.OUTCOME_PUBLISHED


def _erase(w: World, control, store) -> dict:
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, store, el.ledger_from_env())
    out = service.preview(w.owner, "snaptrade", "owner")
    return service.confirm(
        w.owner,
        "snaptrade",
        "owner",
        out["preview_sha256"],
        out["confirm_token"],
        "erase",
    )


def test_replay_after_erasure_or_tamper_is_refused_not_reported(world: World):
    """#1637 review: both publishers run the erasure fence before the replay
    lookup, so a retry of a batch committed before the erasure (its receipt is
    kept, status ``erased``) is refused rather than reported as published.
    """
    w = world
    control = control_for(w)
    snap = sl.cand(w, [sl.pos(w.inst[1], "2", "2")])
    assert w.publish(snap).outcome == sp.OUTCOME_PUBLISHED
    assert w.publish(snap).outcome == sp.OUTCOME_REPLAYED
    act = al.cand(w, [al.row(w, key="snaptrade:bind1:acct1:k0001")], ref="batch:1")
    assert al.publish(w, act).outcome == "published"
    assert al.publish(w, act).outcome == sp.OUTCOME_REPLAYED
    assert _erase(w, control, _store(w))["status"] == "erased"
    assert refused(lambda: w.publish(snap)) == "connector_erased"
    assert refused(lambda: al.publish(w, act)) == "connector_erased"
    ledger = el.ledger_from_env()
    ledger.path.write_text(ledger.path.read_text().splitlines()[0] + "\n")
    assert refused(lambda: w.publish(snap)) == "ledger_truncated"
    assert refused(lambda: al.publish(w, act)) == "ledger_truncated"


def test_eraser_rereads_the_ledger_under_the_anchor_lock(world: World):
    """#1637 review: two erasures for one owner each append to the ledger; the
    later one may commit first. The store re-reads the file after locking the
    anchor, so the earlier one is compared with the current chain, not refused
    as truncated (without the re-read it is).
    """
    w = world
    control = control_for(w)
    w.publish(sl.cand(w, [sl.pos(w.inst[1], "2", "2")]))
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    ledger = el.ledger_from_env()

    def tomb(binding: str) -> cc.Tombstone:
        return cc.Tombstone(
            _uid(), w.owner, "snaptrade", binding, "0" * 64, "1" * 64, sl.T0
        )

    first, second = tomb(w.binding), tomb(_uid())
    chain_first = ledger.append(first)
    chain_second = ledger.append(second)
    store = _store(w)
    store.ledger = ledger
    store.apply(second, chain_second)  # the later erasure commits first
    # no ledger: no re-read (the #1637 store before this review)
    stale = MySqlErasureStore(
        connect=store._connect
    )  # pylint: disable=protected-access
    stale.database, stale.mirror = store.database, store.mirror
    with pytest.raises(er.ErasureRefused) as info:
        stale.apply(first, chain_first)
    assert info.value.reason == "ledger_truncated"
    store.apply(first, chain_first)  # re-read under the lock: accepted
    assert w.count("erasure_tombstones") == 2
    chain = ledger.chain()
    assert control.repo.ledger_anchor(w.owner) == cc.LedgerAnchor(2, chain[2])
    gate = el.connector_refusal(ledger, control.repo, w.owner, "snaptrade", _uid())
    assert gate is None  # fence open: both tombstones in the DB
    assert w.count("account_snapshots") == 0


def test_anchor_backfill_for_an_owner_erased_before_1637(world: World):
    """#1637 review: ``erasure_ledger --anchor`` writes the first anchor of an
    owner erased before the anchor existed, as pdp_eraser, and never moves an
    existing one.
    """
    w = world
    control = control_for(w)
    ledger = el.ledger_from_env()
    t = cc.Tombstone(_uid(), w.owner, "snaptrade", w.binding, "0" * 64, "1" * 64, sl.T0)
    chain = ledger.append(t)
    admin = w.admin()
    _exec(  # a #1580 erasure: tombstone row, no anchor
        admin,
        "INSERT INTO erasure_tombstones (id, owner_id, provider, binding_id,"
        " secret_ref_sha256, preview_sha256, erased_counts, erased_at)"
        " VALUES (%s,%s,'snaptrade',%s,%s,%s,'{}',NOW(6))",
        (t.id, w.owner, w.binding, t.secret_ref_sha256, t.preview_sha256),
    )
    store = _store(w)
    store.ledger = ledger

    def cli(*args: str) -> tuple[int, list[str]]:
        lines: list[str] = []
        code = el.main(
            ["--owner", w.owner, *args],
            repo=control.repo,
            store=store,
            out=lines.append,
            environ={"IMPORT_WIZARD_OWNER_ID": w.owner},
        )
        return code, lines

    assert cli("--anchor") == (
        0,
        [json.dumps({"action": "anchor", "dry_run": True, "entries": 1})],
    )
    assert w.count("erasure_ledger_anchors") == 0
    assert cli("--anchor", "--apply") == (
        0,
        [json.dumps({"action": "anchor", "dry_run": False, "entries": 1})],
    )
    row = _exec(
        admin,
        "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors"
        " WHERE owner_id=%s",
        (w.owner,),
    ).fetchall()
    assert row == ((1, chain[1]),)
    ledger.append(  # another owner's later erasure grows the file
        cc.Tombstone(_uid(), _uid(), "snaptrade", _uid(), "0" * 64, "1" * 64, sl.T0)
    )
    assert cli("--anchor", "--apply") == (
        0,
        [json.dumps({"action": "anchor", "anchor": "present_unchanged"})],
    )
    assert store.anchor(w.owner, ledger.chain()) is False
    again = _exec(
        admin,
        "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors"
        " WHERE owner_id=%s",
        (w.owner,),
    ).fetchall()
    assert again == row
    # the anchor now fences this owner: a rolled-back file is refused
    ledger.path.write_text(ledger.path.read_text().splitlines()[0] + "\n")
    assert cli("--anchor", "--apply") == (
        2,
        [json.dumps({"refused": "ledger_truncated"})],
    )

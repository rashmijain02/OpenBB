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

import json
import os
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

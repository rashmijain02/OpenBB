"""Opt-in live test: erasure and lifecycle guard hardening (#1703, #1704).

On MySQL 8.4, with every canonical migration applied as ``pdp_migrator``
(``migrate_erasure_lifecycle_guard`` included) and restricted users:

* #1703: a re-point ledger row whose walk skips an activity's
  ``effective_revision_id`` is refused (1644), for the administrator too, and
  the skipped revision stays.
* #1704: ``pdp_eraser`` has no DELETE on ``activity_revision_lifecycles``; the
  administrator's delete of a lifecycle row whose revision stays is refused
  (1644); a revision delete (the eraser's, or the #1673 ledger trigger's)
  removes its lifecycle row in the same statement and leaves no record row;
  the erasure ends ``erased`` and counts the lifecycle rows.

Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``,
loopback only, never port 3306, scratch schemas and users dropped). All data is
synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import json

import pytest
from portfolio_utils.portfolio_db import (
    migrate_activity_lifecycle as mal,
    migrate_erasure_lifecycle_guard as mlg,
)

from . import test_activity_publisher_live as al
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_erasure_repoint_live_1673 import (
    INSERT_REPOINT,
    _activity,
    _effective,
    _generations,
    _revision,
)
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

SIDE = mal.TABLE


def _ids(w: World, sql: str) -> set:
    return {r[0] for r in _exec(w.admin(), sql).fetchall()}


def test_repoint_never_skips_an_effective_revision(world: World):
    """#1703: a2 is still activity a's effective revision (a forged state the
    eraser's plan refuses as ``shared_activity_effective``); a ledger row that
    skips it would leave a dangling pointer. Refused even for the
    administrator; a2 stays.
    """
    w = world
    g_csv, g_snap = _generations(w)
    a = _activity(w, "2026-11-02")
    a1 = _revision(w, a, 1, g_csv, None, "csv_import")
    a2 = _revision(w, a, 2, g_snap, a1, "snaptrade")
    a3 = _revision(w, a, 3, g_csv, a2, "csv_import")
    _effective(w, a, a2)
    admin = w.admin()
    admin.autocommit(False)
    try:
        _exec(admin, "DELETE FROM activity_source_links WHERE revision_id=%s", (a2,))
        msg = _rejected(
            admin,
            INSERT_REPOINT,
            (_uid(), w.owner, _uid(), a, a3, a2, a1),
            code=1644,
        )
        assert mlg.EFFECTIVE_SKIPPED in msg
    finally:
        admin.rollback()
        admin.close()
    assert {a1, a2, a3} <= _ids(w, "SELECT id FROM activity_revisions")
    assert w.count("erasure_revision_repoints") == 0
    # the same walk is accepted once a2 is no longer effective
    _effective(w, a, a3)
    admin = w.admin()
    admin.autocommit(False)
    try:
        _exec(admin, "DELETE FROM activity_source_links WHERE revision_id=%s", (a2,))
        _exec(admin, INSERT_REPOINT, (_uid(), w.owner, _uid(), a, a3, a2, a1))
        left = {
            r[0]
            for r in _exec(
                admin,
                "SELECT id FROM activity_revisions WHERE id IN (%s,%s,%s)",
                (a1, a2, a3),
            ).fetchall()
        }
        assert left == {a1, a3}
    finally:
        admin.rollback()
        admin.close()


def test_a_lifecycle_row_goes_only_with_its_revision(world: World):
    """#1704: the eraser cannot delete a lifecycle row at all, nobody can
    delete one whose revision stays, and erasure still removes them with
    their revisions (counted in the tombstone).
    """
    w = world
    al.publish(w, al.cand(w, [al.row(w)]))
    al.publish(w, al.cand(w, [al.row(w, al.KEY_B)], "batch:2"))
    revs = _ids(w, f"SELECT revision_id FROM {SIDE}")
    assert len(revs) == 2
    rid = sorted(revs)[0]
    store = _store(w)
    control = control_for(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    try:
        _rejected(eraser, f"DELETE FROM {SIDE} WHERE revision_id=%s", (rid,), code=1142)
        # its key SELECT stays (the plan reads it)
        assert _exec(eraser, f"SELECT owner_id, revision_id FROM {SIDE}").fetchall()
    finally:
        eraser.close()
    msg = _rejected(
        w.admin(), f"DELETE FROM {SIDE} WHERE revision_id=%s", (rid,), code=1644
    )
    assert mlg.LIFECYCLE_REFUSED in msg
    assert _ids(w, f"SELECT revision_id FROM {SIDE}") == revs
    res = _erase(w, control, store)
    assert res["status"] == "erased", res
    assert res["erased"][SIDE] == 2
    assert w.count(SIDE) == 0 and w.count("activity_revisions") == 0
    assert w.count(mlg.DELETIONS) == 0  # the record never outlives the delete
    counts = _exec(w.admin(), "SELECT erased_counts FROM erasure_tombstones").fetchone()
    assert json.loads(counts[0])[SIDE] == 2


def test_triggers_and_grants_are_in_place(applied):
    admin = applied.admin()
    try:
        names = {
            r[0]
            for r in _exec(
                admin,
                "SELECT trigger_name FROM information_schema.triggers"
                " WHERE trigger_schema=%s",
                (applied.core_db,),
            ).fetchall()
        }
        assert {mlg.REPOINT_BI_V2, mlg.REVISION_BD, mlg.LIFECYCLE_BD_V2} <= names
        assert not {mlg.REPOINT_BI_V1, mlg.LIFECYCLE_BD_V1} & names
        # the revision delete trigger runs after the #1580 revision guard
        order = [
            r[0]
            for r in _exec(
                admin,
                "SELECT trigger_name FROM information_schema.triggers"
                " WHERE trigger_schema=%s AND event_object_table='activity_revisions'"
                " AND action_timing='BEFORE' AND event_manipulation='DELETE'"
                " ORDER BY action_order",
                (applied.core_db,),
            ).fetchall()
        ]
        assert order[-1] == mlg.REVISION_BD and len(order) >= 2
    finally:
        admin.close()

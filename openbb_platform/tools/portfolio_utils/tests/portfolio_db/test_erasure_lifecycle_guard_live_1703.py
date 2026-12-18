"""Opt-in live test: erasure and lifecycle guard hardening (#1703, #1704).

On MySQL 8.4, with every canonical migration applied as ``pdp_migrator``
(``migrate_erasure_lifecycle_guard`` included) and restricted users:

* #1703: a re-point ledger row whose walk skips an activity's
  ``effective_revision_id`` is refused (1644), for the administrator too, and
  the skipped revision stays.
* #1704: ``pdp_eraser`` has no DELETE on ``activity_revision_lifecycles``; a
  direct delete is refused (1644) even for the administrator; a revision
  delete (the eraser's, or the #1673 ledger trigger's) removes its lifecycle
  row by the FK cascade; the erasure ends ``erased`` and counts the lifecycle
  rows. Review F1: ``DELETE IGNORE`` of a still-referenced revision (1451 as a
  warning) keeps the revision AND its lifecycle row.
* The FK swap applies as ``pdp_migrator`` after the #1683 post-backfill
  revokes (no INSERT on the lifecycle table needed).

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
from .test_activity_lifecycle_live import _apply_revokes
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _run_portfolio,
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
    counts = _exec(w.admin(), "SELECT erased_counts FROM erasure_tombstones").fetchone()
    assert json.loads(counts[0])[SIDE] == 2


@pytest.mark.parametrize("reference", ["source_link", "supersedes"])
def test_delete_ignore_of_a_referenced_revision_keeps_its_lifecycle_row(
    world: World, reference: str
):
    """#1704 review F1: ``DELETE IGNORE`` downgrades the RESTRICT FK error
    (1451) to a warning and skips the revision; its lifecycle row must stay
    too (both are SnapTrade-derived, so the revision guard lets it through).
    """
    w = world
    r1 = al.row(w)
    al.publish(w, al.cand(w, [r1]))
    al.publish(w, al.cand(w, [al.fix(r1, amount=al.val("-2"))], "batch:2"))
    first, second = (r[0] for r in al.lineage(w)[1])
    if reference == "supersedes":
        # only the successor's supersedes_revision_id still names the first
        _exec(
            w.admin(),
            "DELETE FROM activity_source_links WHERE revision_id=%s",
            (first,),
        )
    before = _ids(w, f"SELECT revision_id FROM {SIDE}")
    assert {first, second} <= before
    store = _store(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    try:
        cur = _exec(
            eraser,
            "DELETE IGNORE FROM activity_revisions WHERE owner_id=%s AND id=%s",
            (w.owner, first),
        )
        assert cur.rowcount == 0
        warnings = _exec(eraser, "SHOW WARNINGS").fetchall()
        assert [int(code) for _lvl, code, _msg in warnings] == [1451]
    finally:
        eraser.close()
    assert first in _ids(w, "SELECT id FROM activity_revisions")
    assert _ids(w, f"SELECT revision_id FROM {SIDE}") == before


def _lifecycle_fks(admin, db: str) -> dict[str, str]:
    return dict(
        _exec(
            admin,
            "SELECT constraint_name, delete_rule FROM"
            " information_schema.referential_constraints"
            " WHERE constraint_schema=%s AND table_name=%s"
            " AND referenced_table_name='activity_revisions'",
            (db, SIDE),
        ).fetchall()
    )


def test_fk_swap_applies_after_the_lifecycle_revokes(world: World):
    """Production order: #1683 ``--emit-revokes`` (migrator loses INSERT on the
    lifecycle table) runs before this migration. The atomic swap still applies
    as ``pdp_migrator``; a re-run is a no-op.
    """
    w = world
    admin = w.admin()
    _apply_revokes(w)
    # back to the #1683 state of the FK, and forget this migration
    _exec(
        admin,
        f"ALTER TABLE {SIDE} DROP FOREIGN KEY {mlg.FK_CASCADE}, ADD CONSTRAINT"
        f" {mlg.FK_RESTRICT} FOREIGN KEY (owner_id, revision_id)"
        " REFERENCES activity_revisions (owner_id, id)",
    )
    _exec(admin, "DELETE FROM schema_migrations WHERE name=%s", (mlg.MIGRATION_NAME,))
    assert _lifecycle_fks(admin, w.s.core_db) == {mlg.FK_RESTRICT: "NO ACTION"}
    assert _run_portfolio(w.s, mlg.MIGRATION) == 0
    assert _lifecycle_fks(admin, w.s.core_db) == {mlg.FK_CASCADE: "CASCADE"}
    _exec(admin, "DELETE FROM schema_migrations WHERE name=%s", (mlg.MIGRATION_NAME,))
    assert _run_portfolio(w.s, mlg.MIGRATION) == 0  # guarded: skipped
    assert _lifecycle_fks(admin, w.s.core_db) == {mlg.FK_CASCADE: "CASCADE"}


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
        assert {mlg.REPOINT_BI_V2, mlg.LIFECYCLE_BD_V2} <= names
        assert not {mlg.REPOINT_BI_V1, mlg.LIFECYCLE_BD_V1} & names
        assert _lifecycle_fks(admin, applied.core_db) == {mlg.FK_CASCADE: "CASCADE"}
    finally:
        admin.close()

"""Opt-in live test: the ``secret_ref`` pattern on binding UPDATE (#1726, G-7).

Runs on the FS-028 ``world`` of ``test_snapshot_publisher_live.py`` on a
THROWAWAY MySQL 8.4, applies ``migrate_connector_binding_creation`` and then
``migrate_connector_secret_ref_update`` as the owner would (phase 1 as admin,
``--apply`` twice as ``pdp_migrator``). Shows the hole first (direct SQL as
``pdp_owner_control`` writes a malformed ref), then that every account is
refused a malformed or foreign-lock ref on UPDATE, that the disconnect lock
and a valid reconnect ref still pass, that the #1630 locked-ref rule still
holds, and that an UPDATE leaving the ref unchanged is not checked. Gated and
guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards). All data is
synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    connector_control as cc,
    migrate_connector_binding_creation as mbc,
    migrate_connector_secret_ref_update as msu,
)

from .test_connector_binding_creation_live import _apply as _apply_creation
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _scoped,
    applied,
    schemas,
    smoke,
)
from .test_owner_control_binding_insert_revoke_live import (
    _owner_actions_still_work,
    _owner_control_conn,
)
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

ER_SIGNAL = 1644
SET_REF = "UPDATE connector_bindings SET secret_ref = %s WHERE id = %s"
BAD_REFS = [
    "good-ref\n",
    "good ref",
    "x" * 65,
    "",
    "\u212a-kelvin-ref",  # KELVIN SIGN: matches [A-Z] only case-insensitively
    "café",
    "locked:someone-else",  # not the lock of the old value
    None,  # NULL: a ``<>`` change check is NULL and would skip the pattern
]
NON_STRICT_REFS = [None, ""]  # sql_mode='' stores NULL on a NOT NULL column as ''


def _migrate_run(w: World) -> list[str]:
    lines: list[str] = []
    assert msu.run(["--emit-grants=roles"], out=lines.append) == 0
    admin = w.admin()
    try:
        for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
            _exec(admin, stmt)
    finally:
        admin.close()
    scratch = dataclasses.replace(msu.MIGRATION, database=w.s.core_db)

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    out: list[str] = []
    out.append(
        str(
            _migrate.run_migration(
                scratch, ["--apply", "--yes"], connect=connect, out=out.append
            )
        )
    )
    return out


def _apply(w: World) -> None:
    _apply_creation(w)
    for _ in range(2):  # the second run is a no-op (version row)
        out = _migrate_run(w)
        assert out[-1] == "0", out


def _ref(w: World) -> str:
    admin = w.admin()
    try:
        return _exec(
            admin, "SELECT secret_ref FROM connector_bindings WHERE id=%s", (w.binding,)
        ).fetchone()[0]
    finally:
        admin.close()


def _update_triggers(w: World) -> list[str]:
    admin = w.admin()
    try:
        rows = _exec(
            admin,
            "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE "
            "TRIGGER_SCHEMA=%s AND EVENT_OBJECT_TABLE='connector_bindings' AND "
            "EVENT_MANIPULATION='UPDATE' ORDER BY TRIGGER_NAME",
            (w.s.core_db,),
        ).fetchall()
    finally:
        admin.close()
    return [r[0] for r in rows]


def test_apply_swaps_the_bu_trigger_and_is_idempotent(world: World):
    w = world
    assert _update_triggers(w) == ["trg_connector_bindings_bu"]
    _apply(w)
    assert _update_triggers(w) == [msu.NEW_TRIGGER]
    out = _migrate_run(w)
    assert out[-1] == "0" and any("already applied" in ln for ln in out)
    assert _update_triggers(w) == [msu.NEW_TRIGGER]


def test_owner_control_could_write_a_malformed_ref_before(world: World):
    """Reverse check: without the migration, direct SQL bypasses the app."""
    w = world
    _apply_creation(w)
    conn = _owner_control_conn(control_for(w))
    try:
        assert _exec(conn, SET_REF, ("bad ref\n", w.binding)).rowcount == 1
    finally:
        conn.close()
    assert _ref(w) == "bad ref\n"


@pytest.mark.parametrize("ref", BAD_REFS)
def test_malformed_ref_update_is_refused_for_every_account(world: World, ref):
    w = world
    _apply(w)
    conn = _owner_control_conn(control_for(w))
    admin = w.admin()
    try:
        for c in (conn, admin):
            msg = _rejected(c, SET_REF, (ref, w.binding), ER_SIGNAL)
            assert msg == msu.MESSAGE  # value-free
    finally:
        conn.close()
        admin.close()
    assert _ref(w) == "synthetic-key-ref"
    assert not cc._SECRET_REF_RE.fullmatch(ref or "")  # pylint: disable=W0212


@pytest.mark.parametrize("ref", NON_STRICT_REFS)
def test_null_or_empty_ref_is_refused_in_a_non_strict_session(world: World, ref):
    w = world
    _apply(w)
    conn = _owner_control_conn(control_for(w))
    admin = w.admin()
    try:
        for c in (conn, admin):
            _exec(c, "SET SESSION sql_mode = ''")
            msg = _rejected(c, SET_REF, (ref, w.binding), ER_SIGNAL)
            assert msg == msu.MESSAGE
    finally:
        conn.close()
        admin.close()
    assert _ref(w) == "synthetic-key-ref"


def test_preflight_refuses_a_live_binding_with_an_empty_ref(world: World):
    w = world
    _apply_creation(w)
    admin = w.admin()
    try:
        _exec(admin, SET_REF, ("", w.binding))  # legacy row, before the migration
    finally:
        admin.close()
    out = _migrate_run(w)
    assert out[-1] == "2", out
    assert any("empty_secret_ref_not_disconnected: 1 row(s)" in ln for ln in out)
    assert _update_triggers(w) == ["trg_connector_bindings_bu"]
    admin = w.admin()
    try:  # the remedy: repair the ref (or disconnect the binding) first
        _exec(admin, SET_REF, ("repaired-ref", w.binding))
    finally:
        admin.close()
    _apply(w)
    assert _update_triggers(w) == [msu.NEW_TRIGGER]


def test_case_only_change_to_an_invalid_ref_is_refused(world: World):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        # KELVIN SIGN for K: equal under the column's ci collation, not by bytes
        _exec(admin, SET_REF, ("Key-ref", w.binding))
        _rejected(admin, SET_REF, ("Key-ref", w.binding), ER_SIGNAL)
    finally:
        admin.close()
    assert _ref(w) == "Key-ref"


def test_lock_reconnect_and_lock_rule_still_hold(world: World):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        # the disconnect lock of the old value
        _exec(admin, SET_REF, ("locked:synthetic-key-ref", w.binding))
        # the #1630 rule: not back to the ref it locked
        _rejected(admin, SET_REF, ("synthetic-key-ref", w.binding), ER_SIGNAL)
        _exec(admin, SET_REF, ("new-ref.1", w.binding))
    finally:
        admin.close()
    assert _ref(w) == "new-ref.1"


def test_unchanged_ref_on_a_legacy_row_is_not_checked(world: World):
    w = world
    admin = w.admin()
    try:
        _exec(admin, SET_REF, ("legacy ref", w.binding))  # before the migration
    finally:
        admin.close()
    _apply(w)
    admin = w.admin()
    try:
        _exec(
            admin,
            "UPDATE connector_bindings SET state='paused' WHERE id=%s",
            (w.binding,),
        )
        _exec(admin, SET_REF, ("legacy ref", w.binding))  # same value: no change
    finally:
        admin.close()
    assert _ref(w) == "legacy ref"


def test_owner_actions_still_work_after_the_migration(world: World):
    w = world
    _apply(w)
    _owner_actions_still_work(w, control_for(w))

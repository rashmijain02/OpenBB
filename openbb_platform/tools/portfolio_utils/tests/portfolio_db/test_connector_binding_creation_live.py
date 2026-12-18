"""Opt-in live test: one binding per owner and provider (#1710, G-7).

Runs on the FS-028 ``world`` of ``test_snapshot_publisher_live.py`` (core,
facts, publication and the guard modules applied as ``pdp_migrator`` with the
current grant text; one owner with a ``ready`` SnapTrade binding and an active
consent) on a THROWAWAY MySQL 8.4, then applies
``migrate_connector_binding_creation`` as the owner would (phase 1 as admin,
``--apply`` twice as ``pdp_migrator``). It shows the hidden-paused-binding hole
first (a second ``ready`` row with a lower id makes the control plane report
``ready`` for a paused owner), then that every account, the administrator
included, is refused a second row, a non-``consent_required`` state and a
malformed ``secret_ref``; that the unique key alone still refuses a second row;
that the preflight refuses existing duplicates; that the definer needs the new
``state`` grant; and that the owner actions still work. Gated and guarded like
``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only, never port
3306, scratch schemas and users dropped afterwards). All data is synthetic.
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
)

from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _owner,
    _rejected,
    _scoped,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_owner_control_binding_insert_revoke_live import _owner_actions_still_work
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

ER_SIGNAL = 1644  # SIGNAL SQLSTATE '45000'
ER_DUP_ENTRY = 1062
ER_COLUMNACCESS_DENIED = 1143
ER_BAD_NULL = 1048
LOW_ID = "00000000-0000-4000-8000-000000000000"  # sorts before any uuid4
INSERT = (
    "INSERT INTO connector_bindings (id, owner_id, provider, secret_ref, state)"
    " VALUES (%s, %s, %s, %s, %s)"
)
SECOND_ROW = "one binding per owner and provider"


def _migrate_run(w: World) -> list[str]:
    """Phase 1 as admin, then ``--apply`` as pdp_migrator; returns the output."""
    lines: list[str] = []
    assert mbc.run(["--emit-grants=roles"], out=lines.append) == 0
    admin = w.admin()
    try:
        for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
            _exec(admin, stmt)
    finally:
        admin.close()
    scratch = dataclasses.replace(mbc.MIGRATION, database=w.s.core_db)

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
    for _ in range(2):  # the second run is a no-op (version row)
        out = _migrate_run(w)
        assert out[-1] == "0", out


def _one(w: World, sql: str, args=None):
    admin = w.admin()
    try:
        return _exec(admin, sql, args).fetchall()
    finally:
        admin.close()


def _insert_triggers(w: World) -> list[str]:
    rows = _one(
        w,
        "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE "
        "TRIGGER_SCHEMA=%s AND EVENT_OBJECT_TABLE='connector_bindings' AND "
        "EVENT_MANIPULATION='INSERT' ORDER BY TRIGGER_NAME",
        (w.s.core_db,),
    )
    return [r[0] for r in rows]


def _has_key(w: World) -> bool:
    return bool(
        _one(
            w,
            "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s"
            " AND TABLE_NAME='connector_bindings' AND INDEX_NAME=%s",
            (w.s.core_db, mbc.KEY),
        )
    )


def _bindings(w: World, owner: str) -> int:
    return int(
        _one(
            w,
            "SELECT COUNT(*) FROM connector_bindings WHERE owner_id=%s",
            (owner,),
        )[
            0
        ][0]
    )


def test_hidden_paused_binding_is_refused(world: World):
    w = world
    control = control_for(w)
    control.pause(w.owner, "snaptrade")
    assert control.status(w.owner, "snaptrade")["connection_state"] == "paused"
    args = (LOW_ID, w.owner, "snaptrade", "attacker-ref", "ready")

    # reverse check: before the migration the second row hides the pause
    admin = w.admin()
    try:
        assert _exec(admin, INSERT, args).rowcount == 1
        assert control.status(w.owner, "snaptrade")["connection_state"] == "ready"
        _exec(admin, "DELETE FROM connector_bindings WHERE id=%s", (LOW_ID,))
    finally:
        admin.close()
    assert control.status(w.owner, "snaptrade")["connection_state"] == "paused"

    _apply(w)
    admin = w.admin()
    try:
        _rejected(admin, INSERT, args, ER_SIGNAL)
        # even a well-formed consent_required second row is refused
        msg = _rejected(
            admin,
            INSERT,
            (LOW_ID, w.owner, "snaptrade", "other-ref", "consent_required"),
            ER_SIGNAL,
        )
        assert SECOND_ROW in msg and w.owner not in msg
    finally:
        admin.close()
    assert _bindings(w, w.owner) == 1
    assert control.status(w.owner, "snaptrade")["connection_state"] == "paused"


def test_apply_swaps_the_trigger_adds_the_key_and_is_idempotent(world: World):
    w = world
    assert _insert_triggers(w) == ["trg_connector_bindings_bi"]
    assert not _has_key(w)
    _apply(w)
    assert _insert_triggers(w) == [mbc.NEW_TRIGGER]
    assert _has_key(w)
    out = _migrate_run(w)  # a third run: version row, nothing to do
    assert out[-1] == "0" and any("already applied" in ln for ln in out)
    assert _insert_triggers(w) == [mbc.NEW_TRIGGER]


@pytest.mark.parametrize(
    "state", ["ready", "paused", "disconnected", "unconfigured", None]
)
def test_initial_state_must_be_consent_required(world: World, state):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1710s{w.s.tag}")
        if state is None:  # column default 'unconfigured'
            _rejected(
                admin,
                "INSERT INTO connector_bindings (id, owner_id, provider,"
                " secret_ref) VALUES (%s, %s, 'snaptrade', 'good-ref')",
                (_uid(), other),
                ER_SIGNAL,
            )
            _rejected(
                admin,
                INSERT,
                (_uid(), other, "snaptrade", "good-ref", None),
                (ER_SIGNAL, ER_BAD_NULL),
            )
        else:
            msg = _rejected(
                admin, INSERT, (_uid(), other, "snaptrade", "good-ref", state)
            )
            assert "consent_required" in msg
    finally:
        admin.close()
    assert _bindings(w, other) == 0


@pytest.mark.parametrize(
    "ref",
    [
        "good-ref\n",  # MySQL '$' would accept this; '\z' does not
        "good-ref\r\n",
        "\ngood-ref",
        "good ref",
        "locked:good-ref",
        "x" * 65,
        "",
        "K-kelvin-ref",  # KELVIN SIGN: matches [A-Z] only case-insensitively
        "café",
    ],
)
def test_secret_ref_must_match_the_anchored_pattern(world: World, ref):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1710r{w.s.tag}")
        msg = _rejected(
            admin,
            INSERT,
            (_uid(), other, "snaptrade", ref, "consent_required"),
            ER_SIGNAL,
        )
        assert msg == "a new binding needs a valid secret_ref name"  # value-free
    finally:
        admin.close()
    assert _bindings(w, other) == 0
    # the control plane agrees
    assert not cc._SECRET_REF_RE.fullmatch(ref)  # pylint: disable=protected-access


@pytest.mark.parametrize("ref", [None, ""])
def test_null_or_empty_ref_is_refused_in_a_non_strict_session(world: World, ref):
    """BI v2 is null-safe: ``NOT (REGEXP_LIKE(NULL, ...) <=> 1)`` is true."""
    w = world
    _apply(w)
    admin = w.admin()
    try:
        _exec(admin, "SET SESSION sql_mode = ''")
        other = _owner(admin, w.s.core_db, f"o1726n{w.s.tag}")
        msg = _rejected(
            admin,
            INSERT,
            (_uid(), other, "snaptrade", ref, "consent_required"),
            ER_SIGNAL,
        )
        assert msg == "a new binding needs a valid secret_ref name"
    finally:
        admin.close()
    assert _bindings(w, other) == 0


def test_first_binding_is_accepted_and_only_one_per_provider(world: World):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1710a{w.s.tag}")
        good = (_uid(), other, "snaptrade", "A.b_c-" + "9" * 58, "consent_required")
        assert _exec(admin, INSERT, good).rowcount == 1
        for ref in ("another-ref", good[3]):
            _rejected(
                admin,
                INSERT,
                (_uid(), other, "snaptrade", ref, "consent_required"),
                ER_SIGNAL,
            )
        # another provider for the same owner is its own binding
        assert (
            _exec(
                admin, INSERT, (_uid(), other, "other", "ref-1", "consent_required")
            ).rowcount
            == 1
        )
    finally:
        admin.close()
    assert _bindings(w, other) == 2


def test_unique_key_refuses_a_second_row_without_the_trigger(world: World):
    """The key holds under races, where a trigger's EXISTS read does not."""
    w = world
    _apply(w)
    admin = w.admin()
    try:
        _exec(admin, f"DROP TRIGGER {mbc.NEW_TRIGGER}")  # scratch schema only
        _rejected(
            admin,
            INSERT,
            (LOW_ID, w.owner, "snaptrade", "attacker-ref", "ready"),
            ER_DUP_ENTRY,
        )
    finally:
        admin.close()
    assert _bindings(w, w.owner) == 1


def test_preflight_refuses_existing_duplicates(world: World):
    w = world
    admin = w.admin()
    try:
        _exec(
            admin,
            INSERT,
            (LOW_ID, w.owner, "snaptrade", "second-ref", "consent_required"),
        )
    finally:
        admin.close()
    out = _migrate_run(w)
    assert out[-1] == "2", out
    assert any("duplicate_owner_provider_bindings: 1 row(s)" in ln for ln in out)
    assert w.owner not in "\n".join(out)
    # nothing changed: old trigger, no key, no version row
    assert _insert_triggers(w) == ["trg_connector_bindings_bi"]
    assert not _has_key(w)
    admin = w.admin()
    try:
        _exec(admin, "DELETE FROM connector_bindings WHERE id=%s", (LOW_ID,))
    finally:
        admin.close()
    _apply(w)
    assert _insert_triggers(w) == [mbc.NEW_TRIGGER]


def test_definer_needs_the_state_grant(world: World):
    w = world
    _apply(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1710g{w.s.tag}")
        role = f"'{w.s.tag}_pdp_migrator'"
        _exec(
            admin,
            f"REVOKE SELECT (state) ON `{w.s.core_db}`.connector_bindings FROM {role}",
        )
        args = (_uid(), other, "snaptrade", "good-ref", "consent_required")
        _rejected(admin, INSERT, args, ER_COLUMNACCESS_DENIED)  # fails closed
        _exec(
            admin,
            f"GRANT SELECT (state) ON `{w.s.core_db}`.connector_bindings TO {role}",
        )
        assert _exec(admin, INSERT, args).rowcount == 1
    finally:
        admin.close()


def test_owner_actions_still_work_after_the_migration(world: World):
    w = world
    _apply(w)
    _owner_actions_still_work(w, control_for(w))
    assert _bindings(w, w.owner) == 1

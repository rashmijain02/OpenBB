"""Opt-in live test: owner-control INSERT on connector_bindings is revoked (#1678).

Runs on the FS-028 ``world`` of ``test_snapshot_publisher_live.py`` (core,
facts, publication and the guard modules, all as ``pdp_migrator``, current
grant text; one owner with a ready SnapTrade binding and an active consent) on
a THROWAWAY MySQL 8.4. It re-creates a pre-#1678 database by granting
``pdp_owner_control`` the table-level ``INSERT`` every earlier ``migrate_core``
emitted, shows the control plane could then add a binding for another owner or
provider, applies ``migrate_owner_control_binding_insert_revoke`` twice and
checks that INSERT is refused (1142) while the owner actions current code runs
as that role (``ConnectorControl`` over ``MySqlControlRepository``, the mapping
repository's ``lock_owner``) still work and the column ``UPDATE`` grants
survive. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_*``, loopback only, never port 3306, scratch schemas and users
dropped afterwards). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    connector_control as cc,
    migrate_owner_control_binding_insert_revoke as mr,
)
from portfolio_utils.portfolio_db.mapping_mysql import MySqlMappingRepository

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
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

ER_TABLEACCESS_DENIED = 1142
INSERT_BINDING = (
    "INSERT INTO connector_bindings (id, owner_id, provider, secret_ref, state)"
    " VALUES (%s, %s, %s, %s, 'ready')"
)
COLUMN_UPDATE = "UPDATE (`disconnected_at`, `secret_ref`, `state`)"


def _role(w: World) -> str:
    return f"'{w.s.tag}_pdp_owner_control'"


def _binding_grants(w: World) -> list[str]:
    admin = w.admin()
    try:
        rows = _exec(admin, f"SHOW GRANTS FOR {_role(w)}").fetchall()
    finally:
        admin.close()
    return [r[0] for r in rows if ".`connector_bindings`" in r[0]]


def _revoke(w: World) -> None:
    """Owner applies the role-phase text, then ``--apply`` records the version."""
    lines: list[str] = []
    assert mr.run(["--emit-grants=roles"], out=lines.append) == 0
    statements = _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db)
    assert len(statements) == 1
    admin = w.admin()
    try:
        for stmt in statements:
            _exec(admin, stmt)
    finally:
        admin.close()
    scratch = dataclasses.replace(mr.MIGRATION, database=w.s.core_db)

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    out: list[str] = []
    code = _migrate.run_migration(
        scratch, ["--apply", "--yes"], connect=connect, out=out.append
    )
    assert code == 0, out


def _owner_control_conn(control: cc.ConnectorControl):
    conn = control.repo._connect(None)  # pylint: disable=protected-access
    conn.autocommit(True)
    return conn


def _inserts(w: World, other: str, n: int) -> list[tuple]:
    """Bindings only a table-level INSERT allows: another owner, another provider."""
    return [
        (_uid(), other, "snaptrade", f"attacker-ref-{n}"),
        (_uid(), w.owner, f"p{n}", f"attacker-ref-{n}"),
    ]


def _count(w: World) -> int:
    admin = w.admin()
    try:
        return int(
            _exec(admin, "SELECT COUNT(*) FROM connector_bindings").fetchone()[0]
        )
    finally:
        admin.close()


def _assert_narrowed(w: World, control: cc.ConnectorControl, other: str, n: int):
    grants = _binding_grants(w)
    assert len(grants) == 1, grants
    privs = grants[0].split(" ON ", 1)[0]
    assert "INSERT" not in privs, grants
    assert privs.startswith("GRANT SELECT, "), grants
    assert COLUMN_UPDATE in privs, grants  # the revoke kept the column UPDATE
    before = _count(w)
    conn = _owner_control_conn(control)
    try:
        for args in _inserts(w, other, n):
            _rejected(conn, INSERT_BINDING, args, ER_TABLEACCESS_DENIED)
    finally:
        conn.close()
    assert _count(w) == before


def _owner_actions_still_work(w: World, control: cc.ConnectorControl) -> None:
    """Run the real owner-control code paths as the pdp_owner_control user."""
    owner = w.owner
    assert control.status(owner, "snaptrade")["connection_state"] == "ready"
    control.pause(owner, "snaptrade")
    control.resume(owner, "snaptrade")
    control.revoke_consent(owner, "snaptrade")
    control.approve_consent(owner, "snaptrade", f"v{_uid()[:6]}", ["accounts"])
    control.disconnect(owner, "snaptrade", confirm="disconnect")  # revokes consent
    control.approve_consent(owner, "snaptrade", f"v{_uid()[:6]}", ["accounts"])
    control.reconnect(owner, "snaptrade", secret_ref=f"ref-{_uid()[:8]}")
    assert control.status(owner, "snaptrade")["connection_state"] == "verifying"
    # mapping repository: the lock_owner locking read on the owner's bindings
    repo = MySqlMappingRepository(
        connect=control.repo._connect
    )  # pylint: disable=protected-access
    repo.database = w.s.core_db
    with repo.transaction():
        repo.lock_owner(owner)


def test_legacy_owner_control_binding_insert_is_revoked(world: World):
    w = world
    control = control_for(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1678{w.s.tag}")
        # a database provisioned before #1678 (every earlier migrate_core text)
        _exec(
            admin,
            f"GRANT INSERT ON `{w.s.core_db}`.connector_bindings TO {_role(w)}",
        )
    finally:
        admin.close()
    assert "INSERT" in _binding_grants(w)[0].split(" ON ", 1)[0]
    # reverse check: the hole is real, the control plane adds foreign bindings
    conn = _owner_control_conn(control)
    try:
        for args in _inserts(w, other, 1):
            assert _exec(conn, INSERT_BINDING, args).rowcount == 1
    finally:
        conn.close()

    _revoke(w)
    _assert_narrowed(w, control, other, 2)
    grants = _binding_grants(w)

    # re-run: REVOKE IF EXISTS warns, --apply finds its version row
    _revoke(w)
    assert _binding_grants(w) == grants
    _assert_narrowed(w, control, other, 3)

    _owner_actions_still_work(w, control)


def test_revoke_is_noop_on_a_post_1678_database(world: World):
    w = world
    control = control_for(w)
    admin = w.admin()
    try:
        other = _owner(admin, w.s.core_db, f"o1678n{w.s.tag}")
    finally:
        admin.close()
    before = _binding_grants(w)
    assert len(before) == 1 and "INSERT" not in before[0].split(" ON ", 1)[0]
    _revoke(w)
    assert _binding_grants(w) == before
    _assert_narrowed(w, control, other, 4)
    _owner_actions_still_work(w, control)


def test_revoke_ignores_an_unknown_role(world: World):
    w = world
    lines: list[str] = []
    assert mr.run(["--emit-grants=roles"], out=lines.append) == 0
    unknown = "pdp_never_created_1678"
    text = "\n".join(lines).replace("'pdp_owner_control'", f"'{unknown}'")
    statements = _scoped(text, w.s.tag, "openbb_portfolio", w.s.core_db)
    assert len(statements) == 1
    admin = w.admin()
    try:
        for stmt in statements:
            _exec(admin, stmt)  # warning only, no error
        found = _exec(
            admin,
            "SELECT COUNT(*) FROM mysql.user WHERE user = %s",
            (f"{w.s.tag}_{unknown}",),
        ).fetchone()[0]
        assert found == 0
    finally:
        admin.close()

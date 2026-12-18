"""Opt-in live test: a consent revocation is set once and never undone (#1677).

Runs on the ``applied`` schemas of ``test_ddl_live_smoke.py`` (core and the
other base modules, all as ``pdp_migrator``, current grant text) on a THROWAWAY
MySQL 8.4. It first shows the hole (the control plane can clear a revocation),
applies ``migrate_consent_revocation_final`` (phase 1 as admin, ``--apply`` as
the migrator, re-run, and a re-run after its version row is gone), then checks
that a revocation is final for every account while the real control-plane
revocation (``MySqlControlRepository.commit_change``) and other updates still
work. Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``,
loopback only, never port 3306, scratch schemas and users dropped afterwards).
All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    connector_control as cc,
    migrate_consent_revocation_final as mf,
)
from portfolio_utils.portfolio_db.connector_control_mysql import (
    MySqlControlRepository,
)

from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _offline,
    _owner,
    _rejected,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

ER_SIGNAL = 1644
FINAL = "a consent revocation is final"
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _consent(s: Schemas, owner: str, provider: str, revoked: bool) -> str:
    cid = _uid()
    admin = s.admin()
    try:
        _exec(
            admin,
            f"INSERT INTO `{s.core_db}`.consent_policies (id, owner_id, provider,"
            " policy_version, mode, approved_resources, approved_at, revoked_at)"
            " VALUES (%s,%s,%s,%s,'personal_key_read_only','[\"positions\"]',"
            " NOW(6), IF(%s, NOW(6), NULL))",
            (cid, owner, provider, f"v{_uid()[:6]}", int(revoked)),
        )
    finally:
        admin.close()
    return cid


def _revoked_at(s: Schemas, cid: str):
    admin = s.admin()
    try:
        return _exec(
            admin,
            f"SELECT revoked_at FROM `{s.core_db}`.consent_policies WHERE id = %s",
            (cid,),
        ).fetchone()[0]
    finally:
        admin.close()


def _as(s: Schemas, user: tuple[str, str]):
    conn = _connect(s.cfg, s.core_db, *user)
    conn.autocommit(True)
    return conn


def _apply(s: Schemas) -> list[str]:
    """Owner phase 1 as admin, then ``--apply`` as the migrator."""
    lines: list[str] = []
    assert mf.run(["--emit-grants=roles"], out=lines.append) == 0
    admin = s.admin()
    try:
        for stmt in _scoped("\n".join(lines), s.tag, "openbb_portfolio", s.core_db):
            _exec(admin, stmt)
    finally:
        admin.close()
    scratch = dataclasses.replace(mf.MIGRATION, database=s.core_db)

    def connect(_db: str):
        conn = _connect(s.cfg, s.core_db, *s.migrator)
        conn.autocommit(False)
        return conn

    out: list[str] = []
    code = _migrate.run_migration(
        scratch, ["--apply", "--yes"], connect=connect, out=out.append
    )
    assert code == 0, out
    return out


def _triggers(s: Schemas) -> list[tuple]:
    admin = s.admin(s.core_db)
    try:
        return list(
            _exec(
                admin,
                "SELECT TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION"
                " FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()"
                " AND EVENT_OBJECT_TABLE = 'consent_policies'",
            ).fetchall()
        )
    finally:
        admin.close()


def _control(s: Schemas, user: tuple[str, str]) -> MySqlControlRepository:
    def connect(_db: str):
        conn = _connect(s.cfg, s.core_db, *user)
        conn.autocommit(False)
        return conn

    control = MySqlControlRepository(connect=connect, database="openbb_portfolio")
    control.database = s.core_db
    return control


def test_revocation_is_set_once_and_never_undone(applied: Schemas):
    s, db = applied, applied.core_db
    admin = s.admin()
    try:
        owner = _owner(admin, db, "o1677")
        user = _user_for(admin, s.cfg, s.tag, "owner_control")
        s.users.append(user[0])
    finally:
        admin.close()
    sql_set = f"UPDATE `{db}`.consent_policies SET revoked_at = %s WHERE id = %s"

    # reverse check: without the trigger the control plane can undo a revocation
    hole = _consent(s, owner, "hole", revoked=True)
    conn = _as(s, user)
    try:
        assert _exec(conn, sql_set, (None, hole)).rowcount == 1
    finally:
        conn.close()
    assert _revoked_at(s, hole) is None
    assert _triggers(s) == []

    _apply(s)
    out = _apply(s)  # re-run: the version row is recorded
    assert any("already applied" in ln for ln in out), out
    admin = s.admin(db)
    try:  # re-run after a partial failure: the trigger guard skips it
        _exec(
            admin,
            "DELETE FROM schema_migrations WHERE name = %s",
            (mf.MIGRATION_NAME,),
        )
    finally:
        admin.close()
    out = _apply(s)
    assert f"{mf.UPDATE_TRIGGER} already present" in out, out
    assert _triggers(s) == [(mf.UPDATE_TRIGGER, "BEFORE", "UPDATE")]

    open_c = _consent(s, owner, "direct", revoked=False)
    conn = _as(s, user)
    try:
        # NULL -> timestamp: the one allowed change
        assert _exec(conn, sql_set, (T0, open_c)).rowcount == 1
        first = _revoked_at(s, open_c)
        assert first is not None
        # un-revoke and re-date are refused
        assert FINAL in _rejected(conn, sql_set, (None, open_c), ER_SIGNAL)
        later = T0 + timedelta(days=1)
        assert FINAL in _rejected(conn, sql_set, (later, open_c), ER_SIGNAL)
        assert FINAL in _rejected(
            conn, sql_set, (T0 - timedelta(days=1), open_c), ER_SIGNAL
        )
        # writing the same value is not a change
        _exec(conn, sql_set, (first, open_c))
        # a set-based clear over the owner's rows is refused as a whole
        assert FINAL in _rejected(
            conn,
            f"UPDATE `{db}`.consent_policies SET revoked_at = NULL"
            " WHERE owner_id = %s",
            (owner,),
            ER_SIGNAL,
        )
    finally:
        conn.close()
    assert _revoked_at(s, open_c) == first

    # every account, root included, hits the trigger; other columns stay editable
    admin = s.admin(db)
    try:
        assert FINAL in _rejected(
            admin,
            "UPDATE consent_policies SET revoked_at = NULL WHERE id = %s",
            (open_c,),
            ER_SIGNAL,
        )
        cur = _exec(
            admin,
            "UPDATE consent_policies SET gate_ref = 'G4' WHERE id = %s",
            (open_c,),
        )
        assert cur.rowcount == 1
        cur = _exec(
            admin,
            "UPDATE consent_policies SET approved_resources = '[]' WHERE id = %s",
            (_consent(s, owner, "other", revoked=False),),
        )
        assert cur.rowcount == 1
    finally:
        admin.close()
    assert _revoked_at(s, open_c) == first


def test_control_plane_revocation_still_works(applied: Schemas):
    s, db = applied, applied.core_db
    admin = s.admin()
    try:
        owner = _owner(admin, db, "o1677c")
        user = _user_for(admin, s.cfg, s.tag, "owner_control")
        s.users.append(user[0])
    finally:
        admin.close()
    _apply(s)
    old = _consent(s, owner, "snaptrade", revoked=False)
    control = _control(s, user)

    new = cc.ConsentRecord(
        id=_uid(),
        owner_id=owner,
        provider="snaptrade",
        policy_version=f"v{_uid()[:6]}",
        approved_resources=("positions",),
        approved_at=T0,
    )
    # supersede: revoke the active consent and insert the new version
    control.commit_change(
        cc.PolicyChange(
            owner_id=owner,
            provider="snaptrade",
            reason_class="consent_change",
            at=T0,
            new_consent=new,
            revoke_active_consent=True,
        )
    )
    old_revoked = _revoked_at(s, old)
    assert old_revoked is not None
    assert _revoked_at(s, new.id) is None

    # revoke again later: only the open row changes, the old one keeps its time
    control.commit_change(
        cc.PolicyChange(
            owner_id=owner,
            provider="snaptrade",
            reason_class="consent_revoked",
            at=T0 + timedelta(hours=1),
            revoke_active_consent=True,
        )
    )
    assert _revoked_at(s, old) == old_revoked
    assert _revoked_at(s, new.id) is not None
    assert _revoked_at(s, new.id) != old_revoked

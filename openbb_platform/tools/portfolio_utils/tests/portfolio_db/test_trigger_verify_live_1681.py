"""Opt-in live test: an existing trigger is verified by definition (#1681).

Runs on the ``applied`` schemas of ``test_ddl_live_smoke.py`` (every base
migration applied twice as ``pdp_migrator``) on a THROWAWAY MySQL 8.4. Uses
``migrate_consent_revocation_final`` (the #1677 review case): applied as the
migrator, a re-run after its version row is gone is a no-op; an emptied body,
a changed body or a different definer under the same trigger name makes
``--apply`` refuse (exit 2) without recording the version; after the owner
drops the planted trigger, ``--apply`` creates the real one. Gated and guarded
like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only, never
port 3306, scratch schemas and users dropped afterwards). No data rows.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_consent_revocation_final as mf,
)

from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _offline,
    _scoped,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

TABLE = mf.TABLE
NAME = mf.UPDATE_TRIGGER


def _run(s: Schemas) -> tuple[int, str]:
    """``--apply`` as the migrator (phase 1 granted first, as admin)."""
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
    return code, "\n".join(out)


def _admin_sql(s: Schemas, *statements: str) -> None:
    admin = s.admin(s.core_db)
    try:
        for stmt in statements:
            _exec(admin, stmt)
    finally:
        admin.close()


def _forget_version(s: Schemas) -> None:
    admin = s.admin(s.core_db)
    try:
        _exec(
            admin,
            "DELETE FROM schema_migrations WHERE name = %s",
            (mf.MIGRATION_NAME,),
        )
    finally:
        admin.close()


def _recorded(s: Schemas) -> bool:
    admin = s.admin(s.core_db)
    try:
        return (
            _exec(
                admin,
                "SELECT 1 FROM schema_migrations WHERE name = %s",
                (mf.MIGRATION_NAME,),
            ).fetchone()
            is not None
        )
    finally:
        admin.close()


def _plant(s: Schemas, body: str) -> None:
    """Owner/admin replaces the trigger under the same name (definer: admin)."""
    _admin_sql(
        s,
        f"DROP TRIGGER IF EXISTS {NAME}",
        f"CREATE TRIGGER {NAME} BEFORE UPDATE ON {TABLE} FOR EACH ROW\n"
        f"BEGIN\n{body}\nEND",
    )


def test_matching_trigger_is_noop_and_tampered_trigger_is_refused(applied: Schemas):
    s = applied
    code, out = _run(s)
    assert code == 0, out
    assert f"{NAME} ensured" in out, out

    # matching definition: a re-run without the version row is a no-op
    _forget_version(s)
    code, out = _run(s)
    assert code == 0, out
    assert f"{NAME} already present" in out, out
    assert _recorded(s)

    expected_body = mf._update_body()  # pylint: disable=protected-access
    cases = (
        ("    BEGIN END;", "statement"),  # emptied guard (the #1677 review case)
        (expected_body.replace("IS NOT NULL", "IS NULL", 1), "statement"),
        (expected_body, "definer"),  # right body, planted by another account
    )
    for body, field in cases:
        _plant(s, body)
        _forget_version(s)
        code, out = _run(s)
        assert code == 2, out
        assert f"aborted: {NAME} exists but differs" in out, out
        assert field in out and f"DROP TRIGGER {NAME}" in out, out
        assert not _recorded(s), out

    # the owner follows the message: drop it, re-run, the real trigger is back
    _admin_sql(s, f"DROP TRIGGER {NAME}")
    code, out = _run(s)
    assert code == 0, out
    assert f"{NAME} ensured" in out and _recorded(s), out
    _forget_version(s)
    code, out = _run(s)
    assert code == 0 and f"{NAME} already present" in out, out

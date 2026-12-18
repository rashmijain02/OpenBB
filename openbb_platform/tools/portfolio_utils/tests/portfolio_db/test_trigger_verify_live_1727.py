"""Opt-in live test: trigger verification hardening (#1727).

Runs on the ``applied`` schemas of ``test_ddl_live_smoke.py`` on a THROWAWAY
MySQL 8.4 (gated and guarded the same way: ``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards). No data rows.

* An undeclared trigger ``FOLLOWS`` the guard on a guarded table: ``--apply``
  refuses (exit 2) before any DDL, until the owner drops it.
* The right body and definer but another ``sql_mode``: refused (``sql_mode``).
* The SnapTrade mirror migrations: an emptied ``source_erasures`` guard under
  its own name, and an undeclared trigger on a mirror table, are refused.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import migrate_consent_revocation_final as mf
from portfolio_utils.snaptrade_cache import migrate_mirror_erasure as mme

from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _offline,
    _run_mirror,
    applied,
    schemas,
    smoke,
)
from .test_trigger_verify_live_1681 import (
    _admin_sql,
    _forget_version,
    _recorded,
    _run,
)

pytestmark = pytest.mark.integration

TABLE = mf.TABLE
NAME = mf.UPDATE_TRIGGER
PLANTED = "trg_planted_1727"


def _migrator_definer(s: Schemas) -> str:
    conn = _connect(s.cfg, s.core_db, *s.migrator)
    try:
        user, host = str(_exec(conn, "SELECT CURRENT_USER()").fetchone()[0]).rsplit(
            "@", 1
        )
    finally:
        conn.close()
    return f"`{user}`@`{host}`"


def test_unexpected_follows_trigger_and_sql_mode_are_refused(applied: Schemas):
    s = applied
    code, out = _run(s)
    assert code == 0 and f"{NAME} ensured" in out, out

    # 1. a FOLLOWS trigger that undoes the guard's effect on NEW
    _admin_sql(
        s,
        f"CREATE TRIGGER {PLANTED} BEFORE UPDATE ON {TABLE} FOR EACH ROW "
        f"FOLLOWS {NAME} BEGIN SET NEW.revoked_at = OLD.revoked_at; END",
    )
    _forget_version(s)
    code, out = _run(s)
    assert code == 2, out
    assert f"unexpected trigger {PLANTED} on {TABLE}" in out, out
    assert f"DROP TRIGGER {PLANTED}" in out and not _recorded(s), out
    _admin_sql(s, f"DROP TRIGGER {PLANTED}")
    code, out = _run(s)
    assert code == 0 and f"{NAME} already present" in out, out

    # 2. right body and definer, created under another sql_mode
    definer = _migrator_definer(s)
    admin = s.admin(s.core_db)
    try:
        _exec(admin, f"DROP TRIGGER {NAME}")
        _exec(admin, "SET SESSION sql_mode = 'ANSI_QUOTES'")
        _exec(
            admin,
            f"CREATE DEFINER={definer} TRIGGER {NAME} BEFORE UPDATE ON {TABLE} "
            f"FOR EACH ROW\nBEGIN\n{mf._update_body()}\nEND",  # pylint: disable=W0212
        )
    finally:
        admin.close()
    _forget_version(s)
    code, out = _run(s)
    assert code == 2, out
    assert f"{NAME} exists but differs from this migration (sql_mode)" in out, out
    _admin_sql(s, f"DROP TRIGGER {NAME}")
    code, out = _run(s)
    assert code == 0 and f"{NAME} ensured" in out and _recorded(s), out


def _mirror_sql(s: Schemas, *statements: str) -> None:
    admin = s.admin(s.mirror_db)
    try:
        for stmt in statements:
            _exec(admin, stmt)
    finally:
        admin.close()


def _forget_mirror_erasure(s: Schemas) -> None:
    _mirror_sql(
        s,
        f"DELETE FROM schema_migrations WHERE version = '{mme.MIGRATION_VERSION}'",
    )


def test_mirror_erasure_verifies_definitions_and_extra_triggers(
    applied: Schemas, capsys
):
    s = applied
    guard = next(st for st in mme.erasure_table_triggers() if st.name.endswith("_bu"))

    # 1. the #1677 case on the mirror: an emptied append-only guard, same name
    _mirror_sql(
        s,
        f"DROP TRIGGER {guard.name}",
        f"CREATE TRIGGER {guard.name} BEFORE UPDATE ON {mme.ERASURES} "
        "FOR EACH ROW\nBEGIN\nEND",
    )
    _forget_mirror_erasure(s)
    capsys.readouterr()
    assert _run_mirror(s, module=mme) == 2
    err = capsys.readouterr().err
    assert f"{guard.name} exists but differs" in err and "statement" in err, err
    _mirror_sql(s, f"DROP TRIGGER {guard.name}")
    assert _run_mirror(s, module=mme) == 0

    # 2. an undeclared trigger on a mirror table
    _mirror_sql(
        s,
        f"CREATE TRIGGER {PLANTED} BEFORE INSERT ON source_accounts "
        "FOR EACH ROW BEGIN END",
    )
    _forget_mirror_erasure(s)
    capsys.readouterr()
    assert _run_mirror(s, module=mme) == 2
    err = capsys.readouterr().err
    assert f"unexpected trigger {PLANTED} on source_accounts" in err, err
    _mirror_sql(s, f"DROP TRIGGER {PLANTED}")
    assert _run_mirror(s, module=mme) == 0

"""``pdp_owner_control`` updates named columns only (#1674): migration text only.

``test_owner_control_update_revoke_live.py`` proves it on a throwaway MySQL 8.4.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import importlib
import pkgutil
import re

import pytest
from portfolio_utils import portfolio_db
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_core as mc,
    migrate_owner_control_update_revoke as mr,
)

TABLES = ("consent_policies", "connector_bindings", "account_source_links")
TABLE_UPDATE = re.compile(r"\bUPDATE\b(?!\s*\()")


def _statements(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("--")]


def test_requires_core_and_has_no_ddl():
    assert mr.MIGRATION.requires == ((mc.MIGRATION_NAME, mc.MIGRATION_VERSION),)
    assert mr.MIGRATION.database == "openbb_portfolio"
    assert mr.MIGRATION.tables == ()
    assert mr.TABLES == TABLES


def test_role_text_only_ensures_the_role():
    assert _statements(mr.roles_sql()) == [
        "CREATE ROLE IF NOT EXISTS 'pdp_owner_control';"
    ]


def test_table_text_revokes_table_update_then_regrants_columns():
    assert _statements(mr.table_grants_sql()) == [
        "REVOKE IF EXISTS UPDATE ON openbb_portfolio.consent_policies "
        "FROM 'pdp_owner_control' IGNORE UNKNOWN USER;",
        "GRANT UPDATE (revoked_at) ON openbb_portfolio.consent_policies "
        "TO 'pdp_owner_control';",
        "REVOKE IF EXISTS UPDATE ON openbb_portfolio.connector_bindings "
        "FROM 'pdp_owner_control' IGNORE UNKNOWN USER;",
        "GRANT UPDATE (state, secret_ref, disconnected_at) ON "
        "openbb_portfolio.connector_bindings TO 'pdp_owner_control';",
        "REVOKE IF EXISTS UPDATE ON openbb_portfolio.account_source_links "
        "FROM 'pdp_owner_control' IGNORE UNKNOWN USER;",
        "GRANT UPDATE (effective_to, link_state, active_marker) ON "
        "openbb_portfolio.account_source_links TO 'pdp_owner_control';",
    ]


def test_regrant_matches_current_core_grants():
    """The re-grant is exactly what ``migrate_core`` grants today, nothing more."""
    core = set(_statements(mc.grants_sql("tables")))
    for line in _statements(mr.table_grants_sql()):
        if line.startswith("GRANT"):
            assert line in core, line
    # SELECT (and INSERT, except on bindings since #1678) stay table-level in
    # core: the revoke must not touch them
    for table in TABLES:
        privs = "SELECT" if table == "connector_bindings" else "SELECT, INSERT"
        assert (
            f"GRANT {privs} ON openbb_portfolio.{table} TO 'pdp_owner_control';"
        ) in core
    for line in _statements(mr.table_grants_sql()):
        assert "SELECT" not in line and "INSERT" not in line, line


def _migration_modules():
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if info.name.startswith("migrate_"):
            module = importlib.import_module(f"{portfolio_db.__name__}.{info.name}")
            migration = getattr(module, "MIGRATION", None)
            if isinstance(migration, _migrate.Migration):
                yield info.name, migration


def test_no_migration_grants_owner_control_table_update_on_these_tables():
    """The revoke stays effective: nothing re-grants the legacy table UPDATE."""
    pattern = re.compile(
        r"^GRANT\s+(.*?)\s+ON\s+openbb_portfolio\.(\w+)\s+TO\s+'pdp_owner_control'"
    )
    seen = 0
    for name, migration in _migration_modules():
        for fn in (migration.grants, migration.table_grants):
            if fn is None:
                continue
            for line in _statements(fn()):
                found = pattern.match(line)
                if not found or found.group(2) not in TABLES:
                    continue
                seen += 1
                # ``UPDATE (cols)`` is column-level; a bare ``UPDATE`` is not
                assert not TABLE_UPDATE.search(found.group(1)), f"{name}: {line}"
    assert seen >= 6  # core and this migration both name all three tables


def test_emit_grants_prints_the_text_without_connecting():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("emit-grants connected")

    for argv, needle in (
        (["--emit-grants"], "REVOKE IF EXISTS UPDATE ON"),
        (["--emit-grants=roles"], "CREATE ROLE IF NOT EXISTS"),
        (["--emit-grants=tables"], "GRANT UPDATE (revoked_at)"),
    ):
        lines: list[str] = []
        assert mr.run(argv, connect=connect, out=lines.append) == 0
        assert needle in "\n".join(lines)


def test_dry_run_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mr.run([], connect=connect, out=lines.append) == 0
    assert "dry run: nothing executed" in "\n".join(lines)


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_other_targets(db):
    assert mr.run(["--database", db], out=lambda _s: None) == 2
    assert _migrate.PORTFOLIO_DATABASE == "openbb_portfolio"

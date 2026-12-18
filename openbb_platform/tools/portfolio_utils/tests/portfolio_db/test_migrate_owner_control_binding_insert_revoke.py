"""``pdp_owner_control`` never inserts a binding (#1678): migration text only.

``test_owner_control_binding_insert_revoke_live.py`` proves it on a throwaway
MySQL 8.4.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

import portfolio_utils
import pytest
from portfolio_utils import portfolio_db
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_core as mc,
    migrate_owner_control_binding_insert_revoke as mr,
)


def _statements(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("--")]


def test_requires_core_and_has_no_ddl():
    assert mr.MIGRATION.requires == ((mc.MIGRATION_NAME, mc.MIGRATION_VERSION),)
    assert mr.MIGRATION.database == "openbb_portfolio"
    assert mr.MIGRATION.tables == ()
    assert mr.MIGRATION.table_grants is None


def test_role_text_is_one_idempotent_revoke():
    assert _statements(mr.roles_sql()) == [
        "REVOKE IF EXISTS INSERT ON openbb_portfolio.connector_bindings "
        "FROM 'pdp_owner_control' IGNORE UNKNOWN USER;"
    ]


def test_core_grants_bindings_select_and_column_update_only():
    core = _statements(mc.grants_sql("tables"))
    owner = [
        ln
        for ln in core
        if ".connector_bindings " in ln and ln.endswith("'pdp_owner_control';")
    ]
    assert owner == [
        "GRANT SELECT ON openbb_portfolio.connector_bindings "
        "TO 'pdp_owner_control';",
        "GRANT UPDATE (state, secret_ref, disconnected_at) ON "
        "openbb_portfolio.connector_bindings TO 'pdp_owner_control';",
    ]
    # the other column-UPDATE tables keep their INSERT (current code uses it)
    for table in ("consent_policies", "account_source_links", "policy_epochs"):
        assert (
            f"GRANT SELECT, INSERT ON openbb_portfolio.{table} "
            "TO 'pdp_owner_control';"
        ) in core


def _migration_modules():
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if info.name.startswith("migrate_"):
            module = importlib.import_module(f"{portfolio_db.__name__}.{info.name}")
            migration = getattr(module, "MIGRATION", None)
            if isinstance(migration, _migrate.Migration):
                yield info.name, migration


def test_no_migration_grants_owner_control_insert_on_bindings():
    """The revoke stays effective: nothing re-grants INSERT on bindings."""
    pattern = re.compile(
        r"^GRANT\s+(.*?)\s+ON\s+openbb_portfolio\.connector_bindings\s+"
        r"TO\s+'pdp_owner_control'"
    )
    seen = 0
    for name, migration in _migration_modules():
        for fn in (migration.grants, migration.table_grants):
            if fn is None:
                continue
            for line in _statements(fn()):
                found = pattern.match(line)
                if found:
                    seen += 1
                    assert "INSERT" not in found.group(1), f"{name}: {line}"
    assert seen >= 2  # core (SELECT, column UPDATE) and #1674's re-grant


# Admin-only synthetic seeding into a ``_demo`` schema; never runs as
# pdp_owner_control. See #1686 / #1682.
_BINDING_INSERT_ALLOWLIST = {"portfolio_db/demo_seed.py"}


def test_no_package_code_inserts_a_binding():
    """Only the allowlisted demo seeder writes ``INSERT INTO ... connector_bindings``."""
    root = Path(portfolio_utils.__file__).parent
    for allowed in _BINDING_INSERT_ALLOWLIST:
        assert (root / allowed).is_file(), f"stale allowlist entry: {allowed}"
    pattern = re.compile(r"INSERT\s+INTO\s+[`\w.{}]*connector_bindings\b", re.I)
    hits = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    }
    assert hits == _BINDING_INSERT_ALLOWLIST


def test_emit_grants_prints_the_revoke_without_connecting():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("emit-grants connected")

    for argv in (["--emit-grants"], ["--emit-grants=roles"]):
        lines: list[str] = []
        assert mr.run(argv, connect=connect, out=lines.append) == 0
        assert "REVOKE IF EXISTS INSERT ON" in "\n".join(lines)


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

"""``pdp_publisher`` never inserts a decision (#1670): migration text only.

``test_publisher_decision_revoke_live.py`` proves it on a throwaway MySQL 8.4.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_owner_decisions as mo,
    migrate_publication as mp,
    migrate_publisher_decision_revoke as mr,
)


def _statements(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("--")]


def test_requires_publication_and_has_no_ddl():
    assert mr.MIGRATION.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)
    assert mr.MIGRATION.database == "openbb_portfolio"
    assert mr.MIGRATION.tables == ()
    assert mr.MIGRATION.table_grants is None


def test_role_text_is_one_idempotent_revoke():
    assert _statements(mr.roles_sql()) == [
        "REVOKE IF EXISTS INSERT ON openbb_portfolio.reconciliation_decisions "
        "FROM 'pdp_publisher' IGNORE UNKNOWN USER;"
    ]


def test_no_current_migration_grants_the_publisher_a_decision_write():
    """The revoke stays effective: nothing re-grants the legacy INSERT."""
    texts = [mp.grants_sql(), mo.roles_sql(), mo.table_grants_sql()]
    pattern = re.compile(
        r"^GRANT\s+(.*)\s+ON\s+\S*reconciliation_decisions\s+TO\s+'pdp_publisher'"
    )
    for text in texts:
        for line in _statements(text):
            found = pattern.match(line)
            if found:
                assert found.group(1).strip() == "SELECT", line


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

"""Decisions are never deleted (#1626): migration SQL text only, no database.

``test_decision_immutability_live.py`` proves the trigger on a throwaway
MySQL 8.4, together with the erasure path that must stay unaffected.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_decision_immutability as mi,
    migrate_erasure,
    migrate_erasure_hardening,
    migrate_owner_decisions as mo,
)


def test_requires_the_owner_decisions_migration():
    assert mi.MIGRATION.requires == ((mo.MIGRATION_NAME, mo.MIGRATION_VERSION),)
    assert mi.MIGRATION.database == "openbb_portfolio"
    assert mi.MIGRATION.grants is None and mi.MIGRATION.table_grants is None


def test_before_delete_trigger_refuses_every_row():
    (table,) = mi.MIGRATION.tables
    assert table.name == mi.DELETE_TRIGGER
    assert table.ddl.startswith(
        f"CREATE TRIGGER {mi.DELETE_TRIGGER} BEFORE DELETE ON "
        "reconciliation_decisions FOR EACH ROW"
    )
    body = table.ddl.split("BEGIN", 1)[1]
    # unconditional: no IF, no OLD. column read (the definer needs no grant)
    assert "IF " not in body and "OLD." not in body
    assert body.count("SIGNAL SQLSTATE '45000'") == 1
    assert table.guard is not None and "information_schema.TRIGGERS" in table.guard[0]
    assert table.guard[1] == (mi.DELETE_TRIGGER,)


def test_erasure_never_deletes_decisions():
    """No erasure-guard exception is needed while the eraser cannot delete them."""
    assert "reconciliation_decisions" not in migrate_erasure.ERASER_DELETE_TABLES
    texts = [
        migrate_erasure.table_grants_sql(),
        migrate_erasure_hardening.MIGRATION.table_grants(),
    ]
    for text in texts:
        for line in text.splitlines():
            if "reconciliation_decisions" in line:
                assert "DELETE" not in line, line


def test_dry_run_prints_ddl_and_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mi.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "dry run: nothing executed" in text
    assert f"CREATE TRIGGER {mi.DELETE_TRIGGER}" in text


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_other_targets(db):
    assert mi.run(["--database", db], out=lambda _s: None) == 2


def test_apply_aborts_without_the_owner_decisions_migration():
    class Cur:
        def __init__(self):
            self.sql: list[str] = []
            self._one = None

        def execute(self, sql, args=None):
            self.sql.append(sql)
            self._one = ("openbb_portfolio",) if sql == "SELECT DATABASE()" else None

        def fetchone(self):
            return self._one

    class Conn:
        def __init__(self):
            self.cur = Cur()

        def cursor(self):
            return self.cur

        def commit(self):  # pragma: no cover - must not commit
            raise AssertionError

        def close(self):
            return None

    conn = Conn()
    code = mi.run(["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None)
    assert code == 2
    assert not any(s.startswith("CREATE TRIGGER") for s in conn.cur.sql)
    assert _migrate.PORTFOLIO_DATABASE == "openbb_portfolio"

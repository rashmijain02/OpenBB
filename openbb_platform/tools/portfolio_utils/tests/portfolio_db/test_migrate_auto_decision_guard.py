"""Only the reconciler's columns make an auto_policy decision (#1645): SQL text only.

``test_owner_decisions_live.py`` proves the trigger on a throwaway MySQL 8.4:
each owner role is refused, the reconciler still inserts.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import (
    migrate_auto_decision_guard as mg,
    migrate_owner_decisions as mo,
    migrate_publication as mp,
)
from portfolio_utils.portfolio_db.publish import decisions as pd


def test_requires_the_owner_decisions_migration():
    assert mg.MIGRATION.requires == ((mo.MIGRATION_NAME, mo.MIGRATION_VERSION),)
    assert mg.MIGRATION.database == "openbb_portfolio"
    assert mg.MIGRATION.table_grants is None


def test_the_guard_column_is_writable_by_the_reconciler_only():
    col = mg.RECONCILER_ONLY_COLUMN
    assert col in mp.RECONCILER_INSERT_COLUMNS
    assert col in pd.INSERT_COLUMNS  # the persister really writes it
    assert col not in mp.OWNER_CONTROL_DECISION_COLUMNS
    assert col not in mo.OWNER_REVIEW_INSERT_COLUMNS


def test_before_insert_trigger_refuses_auto_rows_without_tolerance():
    (table,) = mg.MIGRATION.tables
    assert table.name == mg.AUTO_COLUMNS_TRIGGER
    assert table.ddl.startswith(
        f"CREATE TRIGGER {mg.AUTO_COLUMNS_TRIGGER} BEFORE INSERT ON "
        "reconciliation_decisions FOR EACH ROW"
    )
    body = table.ddl.split("BEGIN", 1)[1]
    assert "NEW.decided_by = 'auto_policy'" in body
    assert "NEW.tolerance IS NULL" in body
    assert "JSON_TYPE(NEW.tolerance) <> 'OBJECT'" in body
    assert body.count("SIGNAL SQLSTATE '45000'") == 1
    assert table.guard is not None and "information_schema.TRIGGERS" in table.guard[0]
    assert table.guard[1] == (mg.AUTO_COLUMNS_TRIGGER,)


def test_definer_grant_is_phase_one_and_covers_every_column_read():
    text = mg.roles_sql()
    assert (
        "GRANT SELECT (decided_by, tolerance) ON "
        "openbb_portfolio.reconciliation_decisions TO 'pdp_migrator';"
    ) in text
    body = mg.TABLES[0].ddl.split("BEGIN", 1)[1]
    for col in ("decided_by", "tolerance"):
        assert f"NEW.{col}" in body
    lines: list[str] = []
    assert mg.run(["--emit-grants=roles"], out=lines.append) == 0
    assert "pdp_migrator" in "\n".join(lines)
    lines.clear()
    assert mg.run(["--emit-grants=tables"], out=lines.append) == 0
    assert "".join(lines).strip() == ""


def test_dry_run_prints_ddl_and_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mg.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "dry run: nothing executed" in text
    assert f"CREATE TRIGGER {mg.AUTO_COLUMNS_TRIGGER}" in text


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_other_targets(db):
    assert mg.run(["--database", db], out=lambda _s: None) == 2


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
    code = mg.run(["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None)
    assert code == 2
    assert not any(s.startswith("CREATE TRIGGER") for s in conn.cur.sql)

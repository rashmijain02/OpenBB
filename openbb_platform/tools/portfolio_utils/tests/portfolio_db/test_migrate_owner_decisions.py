"""Owner-decision provenance migration (#1571, #1618): SQL text only, no database.

The live test (``test_owner_decisions_live.py``) proves the same rules on a
throwaway MySQL 8.4 as the restricted roles.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_owner_decisions as mo,
    migrate_publication as mp,
)
from portfolio_utils.portfolio_db.publish import (
    decisions as dp,
    owner_decisions as od,
)


def _ddl(name: str) -> str:
    return {t.name: t.ddl for t in mo.MIGRATION.tables}[name]


def _run(argv: list[str]) -> tuple[int, str]:
    lines: list[str] = []
    code = mo.run(argv, out=lines.append)
    return code, "\n".join(lines)


def test_requires_the_publication_migration():
    assert mo.MIGRATION.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)
    assert mo.MIGRATION.database == "openbb_portfolio"


def test_adds_the_review_column_guarded_and_nullable():
    ddl = _ddl(mo.REVIEW_COLUMN_NAME)
    assert ddl.startswith("ALTER TABLE reconciliation_decisions ADD COLUMN")
    assert f"{od.REVIEW_COLUMN} CHAR(64) CHARACTER SET ascii NULL" in ddl
    guard = {t.name: t.guard for t in mo.MIGRATION.tables}[mo.REVIEW_COLUMN_NAME]
    assert guard is not None and "information_schema.COLUMNS" in guard[0]
    assert guard[1] == ("reconciliation_decisions", od.REVIEW_COLUMN)
    # nothing destructive anywhere
    for t in mo.MIGRATION.tables:
        assert not re.search(r"\b(DROP|TRUNCATE|DELETE)\b", t.ddl), t.name


def test_owner_rows_need_the_review_binding_and_auto_rows_must_not_carry_it():
    ddl = _ddl(mo.OWNER_TRIGGER)
    assert "BEFORE INSERT ON reconciliation_decisions" in ddl
    assert "NEW.decided_by = 'owner' AND NEW.owner_review_sha256 IS NULL" in ddl
    assert "NEW.decided_by <> 'owner' AND NEW.owner_review_sha256 IS NOT NULL" in ddl
    assert ddl.count("SIGNAL SQLSTATE '45000'") == 3


def test_account_mapping_owner_rows_name_a_source_account_without_a_review():
    # #1611: the mapping repository's owner rows carry no review hash, so the
    # trigger admits them only as account_mapping rows on a snaptrade: ref
    ddl = _ddl(mo.OWNER_TRIGGER)
    body = ddl.split("BEGIN", 1)[1]
    mapping = body.index("NEW.discrepancy_class = 'account_mapping'")
    assert mapping < body.index("ELSEIF NEW.decided_by = 'owner'")
    assert (
        "NEW.owner_review_sha256 IS NOT NULL OR NEW.candidate_ref NOT LIKE "
        "'snaptrade:%'" in body
    )
    # the publication namespaces never match the mapping prefix
    for ref in ("snapshot:" + "0" * 64, "activity:" + "0" * 64):
        assert not ref.startswith(mo.MAPPING_REF_PREFIX)


def test_decisions_are_never_updated():
    ddl = _ddl(mo.IMMUTABLE_TRIGGER)
    assert "BEFORE UPDATE ON reconciliation_decisions" in ddl
    assert "SIGNAL SQLSTATE '45000'" in ddl
    assert "IF" not in ddl.split("BEGIN", 1)[1]  # unconditional


def test_role_phase_creates_only_the_reviewer_role():
    code, text = _run(["--emit-grants=roles"])
    assert code == 0
    assert "CREATE ROLE IF NOT EXISTS 'pdp_owner_reviewer';" in text
    assert "GRANT" not in text


def test_reconciler_insert_is_column_restricted_without_the_review_column():
    grants = mo.table_grants_sql()
    assert (
        "REVOKE IF EXISTS INSERT ON openbb_portfolio.reconciliation_decisions "
        "FROM 'pdp_reconciler';" in grants
    )
    line = next(
        ln
        for ln in grants.splitlines()
        if ln.startswith("GRANT INSERT (") and "'pdp_reconciler'" in ln
    )
    cols = re.search(r"INSERT \(([^)]*)\)", line).group(1).split(", ")
    assert od.REVIEW_COLUMN not in cols
    # exactly what the #1606 persister inserts, so it keeps working
    assert tuple(cols) == dp.INSERT_COLUMNS


def test_owner_control_writes_only_mapping_columns():
    grants = mo.table_grants_sql().splitlines()
    revoke = grants.index(
        "REVOKE IF EXISTS INSERT, UPDATE ON openbb_portfolio.reconciliation_decisions "
        "FROM 'pdp_owner_control';"
    )
    own = [ln for ln in grants if "'pdp_owner_control'" in ln]
    assert len(own) == 2
    line = next(ln for ln in own if ln.startswith("GRANT INSERT ("))
    assert grants.index(line) > revoke
    cols = re.search(r"INSERT \(([^)]*)\)", line).group(1).split(", ")
    assert tuple(cols) == mp.OWNER_CONTROL_DECISION_COLUMNS
    for forbidden in (od.REVIEW_COLUMN, "approval_policy_id", "tolerance"):
        assert forbidden not in cols


def test_reviewer_role_is_narrow():
    rev = [
        ln for ln in mo.table_grants_sql().splitlines() if "pdp_owner_reviewer" in ln
    ]
    cols = ", ".join(od.INSERT_COLUMNS)
    assert sorted(rev) == sorted(
        [
            "GRANT SELECT ON openbb_portfolio.reconciliation_decisions "
            "TO 'pdp_owner_reviewer';",
            f"GRANT INSERT ({cols}) ON openbb_portfolio.reconciliation_decisions "
            "TO 'pdp_owner_reviewer';",
            "GRANT SELECT ON openbb_portfolio.policy_epochs TO 'pdp_owner_reviewer';",
        ]
    )
    for ln in rev:
        assert "UPDATE" not in ln and "DELETE" not in ln and "*.*" not in ln


def test_reviewer_insert_columns_match_the_writer_and_exclude_policy():
    assert mo.OWNER_REVIEW_INSERT_COLUMNS == od.INSERT_COLUMNS
    assert "approval_policy_id" not in mo.OWNER_REVIEW_INSERT_COLUMNS
    assert "tolerance" not in mo.OWNER_REVIEW_INSERT_COLUMNS


def test_trigger_definer_can_read_the_new_column():
    assert (
        "GRANT SELECT (candidate_ref, decided_by, discrepancy_class, "
        "owner_review_sha256) ON "
        "openbb_portfolio.reconciliation_decisions TO 'pdp_migrator';"
        in mo.table_grants_sql()
    )


def test_publication_grants_agree_for_fresh_installs():
    pub = mp.table_grants_sql()
    assert (
        "GRANT SELECT, INSERT ON openbb_portfolio.reconciliation_decisions "
        "TO 'pdp_reconciler';" not in pub
    )
    assert (
        "GRANT INSERT (" + ", ".join(dp.INSERT_COLUMNS) + ") ON "
        "openbb_portfolio.reconciliation_decisions TO 'pdp_reconciler';" in pub
    )
    own = [ln for ln in pub.splitlines() if "'pdp_owner_control'" in ln]
    inserts = [ln for ln in own if "reconciliation_decisions" in ln and "INSERT" in ln]
    assert inserts == [
        "GRANT INSERT (" + ", ".join(mp.OWNER_CONTROL_DECISION_COLUMNS) + ") ON "
        "openbb_portfolio.reconciliation_decisions TO 'pdp_owner_control';"
    ]
    assert not [ln for ln in own if "reconciliation_decisions" in ln and "UPDATE" in ln]


def test_dry_run_prints_ddl_and_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mo.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "dry run: nothing executed" in text
    assert "ALTER TABLE reconciliation_decisions" in text


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_other_targets(db):
    code, _ = _run(["--database", db])
    assert code == 2


def test_apply_aborts_without_the_publication_migration():
    class Cur:
        def __init__(self):
            self.sql: list[str] = []
            self._one = None

        def execute(self, sql, args=None):
            self.sql.append(sql)
            if sql == "SELECT DATABASE()":
                self._one = ("openbb_portfolio",)
            else:
                self._one = None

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
    lines: list[str] = []
    code = mo.run(["--apply", "--yes"], connect=lambda _d: conn, out=lines.append)
    assert code == 2
    assert not any(s.startswith("ALTER") for s in conn.cur.sql)
    assert _migrate.PORTFOLIO_DATABASE == "openbb_portfolio"

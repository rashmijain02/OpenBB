"""Owner hold release (#1626): migration SQL text only, no database.

``test_hold_release_live.py`` proves the ENUM change and the trigger on a
throwaway MySQL 8.4.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import (
    migrate_decision_immutability as mi,
    migrate_hold_release as mh,
    migrate_owner_decisions as mo,
)
from portfolio_utils.portfolio_db.publish import owner_decisions as od


def test_requires_owner_decisions_and_immutability():
    assert mh.MIGRATION.requires == (
        (mo.MIGRATION_NAME, mo.MIGRATION_VERSION),
        (mi.MIGRATION_NAME, mi.MIGRATION_VERSION),
    )
    assert mh.MIGRATION.database == "openbb_portfolio"
    assert mh.MIGRATION.table_grants is None


def test_enum_gains_released_at_the_end_instantly():
    alter, _trg = mh.MIGRATION.tables
    assert alter.ddl == (
        "ALTER TABLE reconciliation_decisions MODIFY COLUMN outcome "
        "ENUM('accepted','rejected','deferred','released') NOT NULL, "
        "ALGORITHM=INSTANT"
    )
    assert alter.guard is not None
    assert alter.guard[1] == (
        "reconciliation_decisions",
        "enum('accepted','rejected','deferred','released')",
    )
    # the code writes exactly the new value
    assert od.ACTIONS["release"] == mh.RELEASED


def test_release_trigger_binds_owner_ref_and_hash():
    _alter, trg = mh.MIGRATION.tables
    assert trg.ddl.startswith(
        f"CREATE TRIGGER {mh.RELEASE_TRIGGER} BEFORE INSERT ON "
        "reconciliation_decisions FOR EACH ROW"
    )
    body = trg.ddl.split("BEGIN", 1)[1]
    assert "NEW.decided_by <> 'owner'" in body
    assert "NEW.owner_review_sha256 IS NULL" in body
    assert body.count("d.owner_review_sha256 = NEW.owner_review_sha256") == 2
    assert body.count("d.candidate_ref = NEW.candidate_ref") == 2
    assert body.count("SIGNAL SQLSTATE '45000'") == 2
    # both counts are locking reads, so racing releases serialize (#1626 review)
    assert body.count("= NEW.owner_review_sha256 FOR SHARE)") == 2

    # exact comparison: refused unless holds > releases for that hash
    def count(outcome: str) -> str:
        return (
            "(SELECT COUNT(*) FROM reconciliation_decisions d WHERE d.owner_id = "  # noqa: S608
            "NEW.owner_id AND d.candidate_ref = NEW.candidate_ref AND d.decided_by"
            f" = 'owner' AND d.outcome = '{outcome}' AND d.owner_review_sha256 = "
            "NEW.owner_review_sha256 FOR SHARE)"
        )

    flat = " ".join(body.split())
    assert f"IF {count('deferred')} <= {count('released')} THEN" in flat
    # no DELETE/UPDATE trigger is touched: decisions stay append-only
    assert all("DELETE" not in t.ddl for t in mh.MIGRATION.tables)


def test_roles_grant_only_the_definer_columns():
    text = mh.MIGRATION.grants()
    grants = [line for line in text.splitlines() if line.startswith("GRANT")]
    assert grants == [
        "GRANT SELECT (owner_id, candidate_ref, decided_by, outcome, "
        "owner_review_sha256) ON openbb_portfolio.reconciliation_decisions "
        "TO 'pdp_migrator';"
    ]


def test_emit_grants_roles_prints_without_connecting():
    lines: list[str] = []
    assert mh.run(["--emit-grants=roles"], out=lines.append) == 0
    assert any("GRANT SELECT (owner_id" in line for line in lines)


def test_dry_run_prints_ddl_and_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mh.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "dry run: nothing executed" in text
    assert f"CREATE TRIGGER {mh.RELEASE_TRIGGER}" in text
    assert "ALGORITHM=INSTANT" in text


@pytest.mark.parametrize(
    "db", ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache"]
)
def test_refuses_other_targets(db):
    assert mh.run(["--database", db], out=lambda _s: None) == 2
    assert mh.run(["--database", db, "--apply", "--yes"], out=lambda _s: None) == 2

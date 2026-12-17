"""Pointer rollback migration (#1640): SQL text only, no database.

The live test (``test_pointer_rollback_live.py``) proves the same rules on a
throwaway MySQL 8.4 as the restricted role.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

from portfolio_utils.portfolio_db import (
    migrate_erasure_hardening as meh,
    migrate_pointer_rollback as mr,
)
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr


def _ddl(name: str) -> str:
    return {t.name: t.ddl for t in mr.MIGRATION.tables}[name]


def _run(argv: list[str]) -> tuple[int, str]:
    lines: list[str] = []
    code = mr.run(argv, out=lines.append)
    return code, "\n".join(lines)


def test_requires_the_erasure_hardening_migration_and_targets_the_portfolio_schema():
    # #1637: the reused erasure fence reads erasure_ledger_anchors
    assert mr.MIGRATION.requires == ((meh.MIGRATION_NAME, meh.MIGRATION_VERSION),)
    assert mr.MIGRATION.database == "openbb_portfolio"


def test_decision_table_is_owner_scoped_and_checked():
    ddl = _ddl(mr.TABLE)
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {mr.TABLE}")
    assert "owner_id CHAR(36)" in ddl and "fk_pointer_rollback_decisions_owner" in ddl
    assert "resource ENUM('positions','balances')" in ddl
    assert "decided_by ENUM('owner')" in ddl
    assert "channel ENUM('owner_session', 'operator_cli')" in ddl
    assert "to_generation_no < from_generation_no" in ddl
    assert "CHAR_LENGTH(TRIM(reason)) > 0" in ddl
    # erasure may delete a SnapTrade generation a decision names: no FK on ids
    assert "REFERENCES canonical_generations" not in ddl
    assert "REFERENCES accounts" in ddl
    for t in mr.MIGRATION.tables:
        assert not re.search(r"\b(DROP|TRUNCATE|DELETE FROM)\b", t.ddl), t.name


def test_decisions_are_append_only():
    for event in ("UPDATE", "DELETE"):
        name = f"trg_{mr.TABLE}_b{event[0].lower()}"
        ddl = _ddl(name)
        assert f"BEFORE {event} ON {mr.TABLE}" in ddl
        assert "SIGNAL SQLSTATE '45000'" in ddl
        guard = {t.name: t.guard for t in mr.MIGRATION.tables}[name]
        assert guard is not None


def test_insert_columns_match_the_writer():
    assert mr.INSERT_COLUMNS == pr.INSERT_COLUMNS
    ddl = _ddl(mr.TABLE)
    for col in mr.INSERT_COLUMNS:
        assert re.search(rf"\b{col}\b", ddl), col
    assert mr.CHANNELS == pr.CHANNELS and mr.REASON_MAX == pr.REASON_MAX


def test_grants_are_least_privilege():
    code, text = _run(["--emit-grants=tables"])
    assert code == 0
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert all(f"TO '{mr.ROLE}'" in g for g in grants)
    body = "\n".join(grants)
    assert not re.search(r"\b(DELETE|DROP|ALTER|LOCK TABLES|ALL|GRANT OPTION)\b", body)
    assert "*.*" not in body and "openbb_fmp" not in body
    # the pointer: column UPDATE only, never table UPDATE
    assert (
        "GRANT UPDATE (effective_marker, superseded_at) ON "
        "openbb_portfolio.canonical_generations" in body
    )
    table_updates = [g for g in grants if re.match(r"GRANT [^(]*\bUPDATE ON", g)]
    assert table_updates == []
    assert (
        f"GRANT SELECT, INSERT ON openbb_portfolio.{mr.TABLE} TO '{mr.ROLE}';" in body
    )
    # reads elsewhere are column-scoped and never touch an amount column
    for table in mr.READ_COLUMNS:
        line = next(g for g in grants if f".{table} " in g)
        assert line.startswith("GRANT SELECT (")
    assert not re.search(r"\b(amount|market_value|units|price)\b", body)


def test_roles_phase_creates_only_the_rollback_role():
    code, text = _run(["--emit-grants=roles"])
    assert code == 0
    assert f"CREATE ROLE IF NOT EXISTS '{mr.ROLE}';" in text
    assert "GRANT" not in text


def test_dry_run_prints_ddl_and_never_connects():
    def boom(*_a, **_k):
        raise AssertionError("dry run must not connect")

    lines: list[str] = []
    assert mr.run([], connect=boom, out=lines.append) == 0
    assert mr.TABLE in "\n".join(lines)


def test_reader_select_covers_every_column_the_writer_reads():
    sql = " ".join(
        (
            pr.SQL_TARGET_RECEIPT,
            pr.SQL_APPROVAL,
            pr.SQL_REF_DECISIONS,
        )
    )
    for col in ("source_kind", "status", "approval_ref"):
        assert col in mr.READ_COLUMNS["ingest_receipts"] and col in sql
    for col in ("outcome", "candidate_ref", "decided_by", "discrepancy_class"):
        assert col in mr.READ_COLUMNS["reconciliation_decisions"]
    # only what the chain listing joins (the generation's own valid_as_of is used)
    assert mr.READ_COLUMNS["account_snapshots"] == (
        "id",
        "owner_id",
        "completeness",
        "row_count",
    )
    for col in ("completeness", "row_count"):
        assert f"s.{col}" in pr.SQL_LIST_CHAIN


def test_erasure_fence_anchor_read_is_granted():
    assert mr.READ_COLUMNS[meh.ANCHORS] == ("owner_id", "entry_count", "tail_sha256")


def test_connector_fence_reads_are_granted():
    # PRD 21 steps 1-2: binding state and the account's source links, FOR SHARE
    assert "state" in mr.READ_COLUMNS["connector_bindings"]
    for col in ("owner_id", "account_id", "source_kind", "link_state", "active_marker"):
        assert col in mr.READ_COLUMNS["account_source_links"]
    for col in ("source_kind", "status"):
        assert col in mr.READ_COLUMNS["ingest_receipts"]

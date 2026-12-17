"""Account-mapping DDL and grants (#1611): structure, ordering, least privilege."""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    migrate_core as mc,
    migrate_mapping as mm,
    migrate_publication as mp,
)

NEW = (
    "account_discoveries",
    "account_discovery_rejections",
    "account_mapping_profiles",
    "account_review_items",
    "account_mapping_decisions",
)
DDL = {t.name: t.ddl for t in mm.MIGRATION.tables}
quiet = lambda _s: None  # noqa: E731


def _grants(phase: str) -> list[str]:
    lines: list[str] = []
    assert mm.run([f"--emit-grants={phase}"], out=lines.append) == 0
    text = "\n".join(lines)
    return [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("--")
    ]


def test_new_tables_are_created_in_parent_first_order():
    names = [t.name for t in mm.NEW_TABLES]
    assert tuple(names) == NEW
    for name in NEW:
        assert DDL[name].startswith(f"CREATE TABLE IF NOT EXISTS {name} (")


@pytest.mark.parametrize("name", NEW)
def test_every_table_is_owner_scoped(name):
    ddl = DDL[name]
    assert re.search(r"\bowner_id CHAR\(36\)[^,]*NOT NULL", ddl)
    assert (
        f"CONSTRAINT fk_{name}_owner FOREIGN KEY (owner_id) REFERENCES owners (id)"
        in ddl
    )
    if name != "account_mapping_profiles":
        assert f"UNIQUE KEY uq_{name}_owner_id (owner_id, id)" in ddl


@pytest.mark.parametrize(
    ("table", "col", "parent"),
    [
        ("account_discoveries", "binding_id", "connector_bindings"),
        ("account_mapping_profiles", "account_id", "accounts"),
        ("account_review_items", "resolved_by_decision_id", "reconciliation_decisions"),
        ("account_mapping_decisions", "id", "reconciliation_decisions"),
        ("account_mapping_decisions", "target_account_id", "accounts"),
        ("account_mapping_decisions", "review_item_id", "account_review_items"),
    ],
)
def test_children_reference_their_own_owners_parent(table, col, parent):
    assert (
        f"FOREIGN KEY (owner_id, {col}) REFERENCES {parent} (owner_id, id)"
        in DDL[table]
    )


def test_discovery_is_unique_per_owner_and_source_key_and_keeps_digest_only():
    ddl = DDL["account_discoveries"]
    assert "UNIQUE KEY uq_account_discoveries_source (owner_id, source_key)" in ddl
    # institution reference: an HMAC-SHA-256 hex digest column, never the raw ref
    assert "institution_ref CHAR(64) CHARACTER SET ascii NULL" in ddl
    cols = {ln.strip().split()[0] for ln in ddl.splitlines()[1:-1]}
    assert not cols & {"institution_account_id", "number", "account_number", "name"}


def test_decisions_are_append_only_by_trigger():
    trig = DDL["trg_account_mapping_decisions_bu"]
    assert trig.startswith(
        "CREATE TRIGGER trg_account_mapping_decisions_bu BEFORE UPDATE ON "
        "account_mapping_decisions"
    )
    assert "SIGNAL SQLSTATE '45000'" in trig


def test_link_order_column_is_added_with_a_guard():
    alter = next(
        t for t in mm.MIGRATION.tables if t.name == "account_source_links.link_seq"
    )
    assert alter.ddl.startswith("ALTER TABLE account_source_links ADD COLUMN link_seq")
    assert "AUTO_INCREMENT" in alter.ddl and "UNIQUE" in alter.ddl
    assert alter.guard is not None
    assert "information_schema.COLUMNS" in alter.guard[0]


def test_runs_after_publication():
    assert mm.MIGRATION.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)


@pytest.mark.parametrize(
    "name", ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache"]
)
def test_refuses_every_other_database(name):
    out: list[str] = []
    assert mm.run(["--database", name, "--apply", "--yes"], out=out.append) == 2


def test_dry_run_prints_ddl_and_never_connects():
    out: list[str] = []

    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    assert mm.run([], connect=connect, out=out.append) == 0
    text = "\n".join(out)
    assert "CREATE TABLE IF NOT EXISTS account_mapping_decisions" in text
    assert "dry run: nothing executed" in text


def test_grants_reuse_owner_control_and_are_least_privilege():
    roles = _grants("roles")
    assert roles == ["CREATE ROLE IF NOT EXISTS 'pdp_owner_control';"]
    tables = _grants("tables")
    joined = "\n".join(tables)
    for bad in ("DELETE", "*.*", "GRANT OPTION", "ALL PRIVILEGES", "DROP"):
        assert bad not in joined
    assert all(
        st.endswith("TO 'pdp_owner_control';") or "TO 'pdp_migrator';" in st
        for st in tables
    )
    db = mc.DB
    assert f"GRANT INSERT ON {db}.accounts TO 'pdp_owner_control';" in tables
    for table in NEW:
        assert f"GRANT SELECT, INSERT ON {db}.{table} TO 'pdp_owner_control';" in tables
    updates = [st for st in tables if "UPDATE" in st]
    assert updates == [
        f"GRANT UPDATE ({', '.join(mm.DISCOVERY_REFRESH_COLUMNS)}) ON "
        f"{db}.account_discoveries TO 'pdp_owner_control';",
        f"GRANT UPDATE (status, resolved_by_decision_id) ON "
        f"{db}.account_review_items TO 'pdp_owner_control';",
    ]
    # decisions: never updatable by the application role; the reader gets nothing
    assert "account_mapping_decisions TO 'pdp_owner_control'" in joined
    assert "pdp_reader" not in joined


def test_no_schema_wide_or_lock_grants():
    """No LOCK TABLES (it would let the role write-lock facts and generations)."""
    text = "\n".join(_grants("roles") + _grants("tables"))
    assert "LOCK TABLES" not in text
    assert ".* TO" not in text


def test_review_items_allow_one_open_item_per_source():
    ddl = DDL["account_review_items"]
    assert (
        "open_marker TINYINT GENERATED ALWAYS AS "
        "(IF(status = 'open', 1, NULL)) STORED" in ddl
    )
    assert (
        "UNIQUE KEY uq_account_review_items_open (owner_id, source_key, open_marker)"
        in ddl
    )


def test_review_items_can_only_move_open_to_resolved_by_trigger():
    trig = DDL["trg_account_review_items_bu"]
    assert trig.startswith(
        "CREATE TRIGGER trg_account_review_items_bu BEFORE UPDATE ON "
        "account_review_items"
    )
    for clause in (
        "OLD.status <> 'open'",
        "NEW.status <> 'resolved'",
        "NEW.resolved_by_decision_id IS NULL",
    ):
        assert clause in trig
    # the trigger's definer (the migrator) reads exactly those columns
    assert (
        "GRANT SELECT (status, resolved_by_decision_id) ON "
        "openbb_portfolio.account_review_items TO 'pdp_migrator';"
    ) in _grants("tables")


def test_refresh_columns_exclude_identity():
    assert "source_key" not in mm.DISCOVERY_REFRESH_COLUMNS
    assert "owner_id" not in mm.DISCOVERY_REFRESH_COLUMNS
    assert "binding_id" not in mm.DISCOVERY_REFRESH_COLUMNS

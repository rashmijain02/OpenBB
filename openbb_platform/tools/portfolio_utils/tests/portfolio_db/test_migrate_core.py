"""FS-011 canonical core DDL: structure, refusal, dry-run, idempotence, grants."""

# ruff: noqa: D101, D102, D103, S608

from __future__ import annotations

import ast
import inspect
import re

import pytest
from portfolio_utils.portfolio_db import migrate_core as mc

from .test_migrate_helper import FakeConn

EXPECTED = {
    "owners",
    "households",
    "owner_memberships",
    "application_grants",
    "consent_policies",
    "policy_epochs",
    "connector_bindings",
    "connector_lifecycle_events",
    "accounts",
    "account_source_links",
    "account_classifications",
    "account_annotations",
    "portfolios",
    "portfolio_account_assignments",
    "portfolio_groupings",
    "instruments",
    "instrument_source_aliases",
}
DDL = {t.name: t.ddl for t in mc.TABLES}
ID_TYPE = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"


def _columns(ddl: str) -> dict[str, str]:
    cols = {}
    for raw in ddl.splitlines()[1:-1]:
        line = raw.strip().rstrip(",")
        if re.match(r"(CONSTRAINT|UNIQUE|INDEX|PRIMARY|KEY)\b", line):
            continue
        name, _, rest = line.partition(" ")
        cols[name.strip("`")] = rest
    return cols


def test_exact_table_set_in_dependency_order():
    assert set(mc.TABLE_NAMES) == EXPECTED
    order = list(mc.TABLE_NAMES)
    assert order.index("owners") == 0
    assert order.index("households") < order.index("accounts")
    assert order.index("accounts") < order.index("account_source_links")
    assert order.index("connector_bindings") < order.index("account_source_links")


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_every_table_is_idempotent_innodb_with_owner_scope(name):
    ddl = DDL[name]
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {name} (")
    assert "ENGINE=InnoDB" in ddl and "utf8mb4" in ddl
    cols = _columns(ddl)
    assert cols["owner_id"].startswith(ID_TYPE)
    assert "NOT NULL" in cols["owner_id"]
    if name != "owners":
        assert f"fk_{name}_owner FOREIGN KEY (owner_id) REFERENCES owners" in ddl


def test_owner_scope_check_on_owners():
    assert "CHECK (owner_id = id)" in DDL["owners"]


@pytest.mark.parametrize("name", sorted(EXPECTED - {"policy_epochs"}))
def test_primary_keys_are_opaque_uuid_or_internal_rowid(name):
    cols = _columns(DDL[name])
    if name == "connector_lifecycle_events":
        assert "AUTO_INCREMENT" in cols["id"]  # internal, never exposed by an API
    else:
        assert cols["id"].startswith(ID_TYPE)
        assert "PRIMARY KEY" in cols["id"]
        assert "AUTO_INCREMENT" not in cols["id"]


def test_policy_epochs_composite_key():
    assert "PRIMARY KEY (owner_id, epoch)" in DDL["policy_epochs"]


def test_remote_ids_only_in_namespaced_alias_tables():
    for name, ddl in DDL.items():
        cols = _columns(ddl)
        remote = [c for c in cols if c.startswith("remote_")]
        if name == "account_source_links":
            assert remote == ["remote_account_id"]
            assert "source_key" in cols and "binding_id" in cols
            assert "VARCHAR(128)" in cols["remote_account_id"]
        else:
            assert not remote, name
    assert "source_key" in _columns(DDL["instrument_source_aliases"])
    for name in ("accounts", "instruments", "portfolios"):
        assert "remote" not in DDL[name].lower()


def test_active_marker_unique_keys():
    assert (
        "UNIQUE KEY uq_account_source_links_active (source_key, active_marker)"
        in DDL["account_source_links"]
    )
    assert "(owner_id, source_key, active_marker)" in DDL["instrument_source_aliases"]
    assert "active_marker TINYINT NULL" in DDL["account_source_links"]


def test_new_links_default_to_excluded():
    assert "DEFAULT 'excluded'" in DDL["account_source_links"]


def test_unmapped_links_may_have_no_account_but_included_needs_one():
    """FS-016: discovered-but-unmapped and excluded links exist without an account."""
    ddl = DDL["account_source_links"]
    assert _columns(ddl)["account_id"] == f"{ID_TYPE} NULL"
    assert "CHECK (link_state <> 'included' OR account_id IS NOT NULL)" in ddl


CORE_FKS = [
    ("owner_memberships", "household_id", "households"),
    ("connector_lifecycle_events", "binding_id", "connector_bindings"),
    ("accounts", "household_id", "households"),
    ("account_source_links", "account_id", "accounts"),
    ("account_source_links", "binding_id", "connector_bindings"),
    ("account_classifications", "account_id", "accounts"),
    ("account_annotations", "account_id", "accounts"),
    ("portfolios", "household_id", "households"),
    ("portfolio_account_assignments", "portfolio_id", "portfolios"),
    ("portfolio_account_assignments", "account_id", "accounts"),
    ("portfolio_groupings", "portfolio_id", "portfolios"),
    ("instrument_source_aliases", "instrument_id", "instruments"),
]


@pytest.mark.parametrize("name,col,parent", CORE_FKS)
def test_child_fks_are_owner_scoped_composites(name, col, parent):
    assert (
        f"CONSTRAINT fk_{name}_{col} FOREIGN KEY (owner_id, {col}) "
        f"REFERENCES {parent} (owner_id, id)" in DDL[name]
    )
    assert f"UNIQUE KEY uq_{parent}_owner_id (owner_id, id)" in DDL[parent]


def test_no_fk_references_a_bare_parent_id_except_owners():
    for name, ddl in DDL.items():
        for cols, parent in re.findall(
            r"FOREIGN KEY \(([\w, ]+)\) REFERENCES (\w+)", ddl
        ):
            assert (
                cols == "owner_id"
                if parent == "owners"
                else cols.startswith("owner_id, ")
            ), (name, cols, parent)


def test_design_unique_keys_present():
    expect = {
        "households": "(owner_id, slug)",
        "owner_memberships": "(owner_id, household_id, effective_from)",
        "consent_policies": "(owner_id, provider, policy_version)",
        "connector_bindings": "(owner_id, provider, secret_ref)",
        "accounts": "(owner_id, masked_label)",
        "account_classifications": "(account_id, effective_from)",
        "portfolios": "(owner_id, label)",
        "portfolio_account_assignments": "(portfolio_id, account_id, effective_from)",
        "portfolio_groupings": "(owner_id, kind, item_key, effective_from)",
    }
    for table, key in expect.items():
        assert "UNIQUE KEY" in DDL[table] and key in DDL[table], table
    assert "(owner_id, legacy_label)" in DDL["accounts"]


def test_instrument_symbol_and_cusip_are_not_unique_identity():
    ddl = DDL["instruments"]
    assert "INDEX idx_instruments_symbol (owner_id, primary_symbol)" in ddl
    assert "INDEX idx_instruments_cusip (owner_id, cusip)" in ddl
    # only the owner-scoped id key is unique; symbol and cusip never are
    uniques = re.findall(r"UNIQUE KEY \w+ \(([^)]*)\)", ddl)
    assert uniques == ["owner_id, id"]


def test_currency_never_defaulted_and_weights_are_fractions():
    for name in ("accounts", "portfolios", "instruments"):
        for col, rest in _columns(DDL[name]).items():
            if col in ("base_currency", "reporting_currency", "currency"):
                assert "DEFAULT" not in rest and "NOT NULL" in rest
    assert (
        "allocation_weight DECIMAL(13,10) NULL" in DDL["portfolio_account_assignments"]
    )


def test_local_notes_separate_from_provider_fields():
    notes = _columns(DDL["account_annotations"])
    assert {"note_kind", "body", "account_id"} <= set(notes)
    assert not [c for c in notes if c.startswith(("remote_", "source_"))]
    assert "body TEXT NOT NULL" in DDL["account_annotations"]


def test_secret_ref_is_a_name_column_not_a_value_store():
    cols = _columns(DDL["connector_bindings"])
    assert "secret_ref" in cols and "VARCHAR(128)" in cols["secret_ref"]
    assert not [
        c
        for c in cols
        if "password" in c or "token" in c or "secret" in c.replace("secret_ref", "")
    ]


def test_consent_and_epoch_tables_carry_policy_fields():
    consent = _columns(DDL["consent_policies"])
    assert {
        "policy_version",
        "mode",
        "approved_resources",
        "approved_at",
        "revoked_at",
    } <= set(consent)
    assert {"epoch", "changed_at", "reason_class"} <= set(
        _columns(DDL["policy_epochs"])
    )
    assert "policy_epoch" in _columns(DDL["application_grants"])


def test_no_destructive_or_legacy_statements():
    for ddl in DDL.values():
        assert not re.search(r"\b(DROP|ALTER|TRUNCATE|DELETE|RENAME)\b", ddl, re.I)
    allnames = " ".join(DDL)
    for legacy in ("owner_config", "account_register", "Portfolio_Positions"):
        assert legacy not in allnames


def test_dry_run_prints_target_and_all_ddl_without_connecting(capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mc.run([], connect=boom) == 0
    out = capsys.readouterr().out
    assert "target database: openbb_portfolio" in out
    for name in EXPECTED:
        assert f"CREATE TABLE IF NOT EXISTS {name} (" in out
    assert "dry run" in out


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_forbidden_targets(db, capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mc.run(["--database", db, "--apply", "--yes"], connect=boom) == 2
    assert "refused" in capsys.readouterr().out


def test_apply_is_idempotent_with_fake_cursor():
    conn = FakeConn()
    quiet = lambda _s: None  # noqa: E731
    assert mc.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 0
    creates = [s for s in conn.log if s.startswith("CREATE TABLE IF NOT EXISTS")]
    # version table + every core table
    assert len(creates) == len(EXPECTED) + 1
    mark = len(conn.log)
    assert mc.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 0
    again = [s for s in conn.log[mark:] if s.startswith("CREATE TABLE IF NOT EXISTS t")]
    assert not [s for s in conn.log[mark:] if "owners" in s]
    assert again == []


def test_apply_aborts_when_connected_to_wrong_database():
    conn = FakeConn(database_name="openbb_fmp_cache_test")
    rc = mc.run(["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None)
    assert rc == 2
    assert not [s for s in conn.log if s.upper().startswith(("CREATE", "INSERT"))]


def _grant_lines():
    return [ln for ln in mc.grants_sql().splitlines() if ln.startswith("GRANT")]


def test_emit_grants_prints_grant_text_only(capsys):
    assert mc.run(["--emit-grants"], connect=lambda _d: 1 / 0) == 0
    out = capsys.readouterr().out
    assert "GRANT SELECT" in out
    assert "CREATE TABLE IF NOT EXISTS openbb_portfolio.schema_migrations" in out
    assert out.count("CREATE TABLE") == 1  # only the owner-run version table


def test_migrator_can_read_and_write_schema_migrations():
    roles = mc.grants_sql("roles")
    assert (
        "GRANT SELECT, INSERT ON openbb_portfolio.schema_migrations "
        "TO 'pdp_migrator';" in roles
    )
    assert "schema_migrations" not in mc.grants_sql("tables")


def test_grant_phases_split_and_bare_prints_both(capsys):
    roles, tables = mc.grants_sql("roles"), mc.grants_sql("tables")
    assert "CREATE ROLE" in roles and "CREATE ROLE" not in tables
    assert "TO 'pdp_reader'" in tables and "TO 'pdp_reader'" not in roles
    # every per-table grant names a table created by --apply, never schema_migrations
    assert mc.run(["--emit-grants=roles"], connect=lambda _d: 1 / 0) == 0
    assert capsys.readouterr().out.strip() == roles
    assert mc.run(["--emit-grants=tables"], connect=lambda _d: 1 / 0) == 0
    assert capsys.readouterr().out.strip() == tables
    assert mc.run(["--emit-grants"], connect=lambda _d: 1 / 0) == 0
    out = capsys.readouterr().out
    assert "-- phase 1/2" in out and "-- phase 2/2" in out
    assert out.index("-- phase 1/2") < out.index(roles.splitlines()[1])
    assert out.index(roles.splitlines()[-1]) < out.index("-- phase 2/2")
    assert out.index("-- phase 2/2") < out.index(tables.splitlines()[-1])


EXACT_OWNER_CONTROL = {
    "consent_policies": "SELECT, INSERT",
    "connector_bindings": "SELECT",  # no INSERT (#1678)
    "account_source_links": "SELECT, INSERT",
    "account_classifications": "SELECT, INSERT, UPDATE",
    "account_annotations": "SELECT, INSERT, UPDATE",
    "portfolios": "SELECT, INSERT, UPDATE",
    "portfolio_account_assignments": "SELECT, INSERT, UPDATE",
    "portfolio_groupings": "SELECT, INSERT, UPDATE",
    "policy_epochs": "SELECT, INSERT",
    "connector_lifecycle_events": "SELECT, INSERT",
}


def test_owner_control_matches_privileges_contract_exactly():
    got = {}
    for ln in _grant_lines():
        m = re.match(
            r"GRANT (.+) ON openbb_portfolio\.(\w+) TO 'pdp_owner_control';", ln
        )
        if m and not m.group(1).startswith("UPDATE ("):
            got[m.group(2)] = m.group(1)
    for table in (
        "owners",
        "households",
        "owner_memberships",
        "accounts",
        "application_grants",
        "instruments",
        "instrument_source_aliases",
    ):
        assert got[table] == "SELECT", table
    for table, privs in EXACT_OWNER_CONTROL.items():
        assert got[table] == privs, table


# Columns the control plane / mapping repository actually update (#1558, #1611).
EXACT_OWNER_CONTROL_COLUMNS = {
    "consent_policies": "revoked_at",
    "connector_bindings": "state, secret_ref, disconnected_at",
    "account_source_links": "effective_to, link_state, active_marker",
    # only so SELECT ... FOR UPDATE is allowed; a trigger refuses every update
    "policy_epochs": "changed_at",
}


def test_owner_control_column_updates_are_exact():
    got = {}
    for ln in _grant_lines():
        m = re.match(
            r"GRANT UPDATE \((.+)\) ON openbb_portfolio\.(\w+) TO 'pdp_owner_control';",
            ln,
        )
        if m:
            got[m.group(2)] = m.group(1)
    assert got == EXACT_OWNER_CONTROL_COLUMNS


def test_policy_epochs_refuse_every_update_by_trigger():
    names = [t.name for t in mc.MIGRATION.tables]
    assert names == [*mc.TABLE_NAMES, *(t.name for t in mc.TRIGGERS)]
    (trig,) = mc.TRIGGERS
    assert trig.ddl.startswith(
        "CREATE TRIGGER trg_policy_epochs_bu BEFORE UPDATE ON policy_epochs"
    )
    assert "SIGNAL SQLSTATE '45000'" in trig.ddl
    assert "OLD." not in trig.ddl and "NEW." not in trig.ddl  # definer reads nothing
    assert trig.guard is not None


def test_active_marker_is_checked_to_one_or_null():
    for name in ("account_source_links", "instrument_source_aliases"):
        assert "CHECK (active_marker = 1)" in DDL[name], name


def test_grants_are_least_privilege():
    text = mc.grants_sql()
    assert not re.search(r"\bDELETE\b", text)
    assert "GRANT OPTION" not in text
    assert "*.*" not in text
    assert "openbb_fmp_cache" not in text
    assert not re.search(r"fmp|\bai\b|widget", text, re.I)
    for line in _grant_lines():
        assert " TO 'pdp_" in line
        assert "ON openbb_portfolio." in line


def test_reader_cannot_read_secret_ref():
    reader = [ln for ln in _grant_lines() if "TO 'pdp_reader'" in ln]
    assert not [
        ln
        for ln in reader
        if "ON openbb_portfolio.connector_bindings" in ln and "(" not in ln
    ]
    col = [ln for ln in reader if "connector_bindings" in ln]
    assert len(col) == 1 and "secret_ref" not in col[0]
    assert "secret_ref" in mc.grants_sql()  # sync writer legitimately has it


def test_append_only_tables_have_no_update_for_owner_control():
    for ln in _grant_lines():
        if "openbb_portfolio.connector_lifecycle_events " in ln:
            assert "UPDATE" not in ln
        if "openbb_portfolio.policy_epochs " in ln and "UPDATE" in ln:
            # the locking-read column grant only; the trigger refuses updates
            assert ln == (
                "GRANT UPDATE (changed_at) ON openbb_portfolio.policy_epochs "
                "TO 'pdp_owner_control';"
            )


def test_module_never_imports_fmp_cached():
    for mod in (mc, inspect.getmodule(mc.run_migration)):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not [a for a in node.names if "fmp_cached" in a.name]
            if isinstance(node, ast.ImportFrom):
                assert "fmp_cached" not in (node.module or "")

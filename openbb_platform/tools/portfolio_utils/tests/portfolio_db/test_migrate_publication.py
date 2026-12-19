"""FS-012b publication, decision and valuation DDL: structure, FKs, ordering, grants."""

# ruff: noqa: D101, D102, D103, S608

from __future__ import annotations

import ast
import inspect
import re

import pytest
from portfolio_utils.portfolio_db import (
    migrate_core as mc,
    migrate_facts as mf,
    migrate_publication as mp,
)

EXPECTED = [
    "approval_policies",
    "source_precedence",
    "reconciliation_decisions",
    "ingest_receipts",
    "canonical_generations",
    "source_lineage",
    "privacy_classifications",
    "legacy_import_runs",
    "valuation_runs",
    "fx_references",
    "valuation_components",
]
DDL = {t.name: t.ddl for t in mp.NEW_TABLES}
FACT_DDL = {t.name: t.ddl for t in mf.TABLES}
CORE_NAMES = {t.name for t in mc.TABLES}
CORE_DDL = {t.name: t.ddl for t in mc.TABLES}
FACTS = (mf.MIGRATION_NAME, mf.MIGRATION_VERSION)
quiet = lambda _s: None  # noqa: E731


def _columns(ddl: str) -> dict[str, str]:
    cols = {}
    for raw in ddl.splitlines()[1:-1]:
        line = raw.strip().rstrip(",")
        if re.match(r"(CONSTRAINT|UNIQUE|INDEX|PRIMARY|KEY)\b", line):
            continue
        name, _, rest = line.partition(" ")
        cols[name] = rest
    return cols


class Cur:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        s = sql.strip().upper()
        if s.startswith("SELECT DATABASE"):
            self._row = (self.conn.db,)
        elif s.startswith("SELECT 1 FROM SCHEMA_MIGRATIONS"):
            self._row = (1,) if tuple(params) in self.conn.applied else None
        elif s.startswith("SELECT 1 FROM INFORMATION_SCHEMA"):
            self._row = (1,) if tuple(params) in self.conn.fks else None
        elif s.startswith("SELECT CURRENT_USER"):
            self._row = ("pdp_migrator@%", "STRICT_TRANS_TABLES")
        elif s.startswith("SELECT ACTION_STATEMENT"):
            # what information_schema.TRIGGERS holds for a created trigger (#1681)
            self._row = self.conn.triggers.get(params[0])
        elif s.startswith("INSERT INTO SCHEMA_MIGRATIONS"):
            self.conn.applied.add(tuple(params))
        elif s.startswith("ALTER TABLE"):
            mt = re.match(r"ALTER TABLE (\w+) ADD CONSTRAINT (\w+)", sql)
            self.conn.fks.add(mt.groups())
        elif s.startswith("CREATE TRIGGER"):
            self.conn.fks.add((sql.split()[2],))
            mt = re.match(r"CREATE TRIGGER (\w+) (\w+) (\w+) ON (\w+)", sql)
            name, timing, event, table = mt.groups()
            body = sql[sql.index("BEGIN") :]
            self.conn.triggers[name] = (
                body,
                timing,
                event,
                table,
                "pdp_migrator@%",
                "STRICT_TRANS_TABLES",
            )

    def fetchone(self):
        return self._row


class Conn:
    def __init__(self, applied=(), db="openbb_portfolio", fks=()):
        self.applied = set(applied)
        self.fks = set(fks)
        self.triggers: dict = {}
        self.db = db
        self.log: list = []
        self.closed = False

    def sql(self):
        return [s for s, _ in self.log]

    def cursor(self):
        return Cur(self)

    def commit(self):
        pass

    def close(self):
        self.closed = True


def _ddl(conn):
    return [
        s
        for s in conn.sql()
        if s.startswith(("CREATE TABLE IF", "ALTER")) and "schema_migrations" not in s
    ]


def _run(conn, *args):
    return mp.run(["--apply", "--yes", *args], connect=lambda _d: conn, out=quiet)


# --- structure ---------------------------------------------------------------
def test_exact_table_set_in_dependency_order():
    assert [t.name for t in mp.NEW_TABLES] == EXPECTED
    seen = set(CORE_NAMES) | set(mf.TABLE_NAMES)
    for t in mp.NEW_TABLES:
        for parent in re.findall(r"REFERENCES (\w+) \(", t.ddl):
            assert parent in seen or parent == t.name, (t.name, parent)
        seen.add(t.name)


@pytest.mark.parametrize("name", EXPECTED)
def test_idempotent_innodb_owner_scoped_with_owner_fk(name):
    ddl = DDL[name]
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {name} (")
    assert "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" in ddl
    cols = _columns(ddl)
    assert cols["owner_id"].startswith("CHAR(36) CHARACTER SET ascii")
    assert "NOT NULL" in cols["owner_id"]
    assert f"fk_{name}_owner FOREIGN KEY (owner_id) REFERENCES owners (id)" in ddl
    assert "created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)" in ddl


@pytest.mark.parametrize(
    "name,rowid",
    [
        (n, n in {"source_lineage", "privacy_classifications", "valuation_components"})
        for n in EXPECTED
    ],
)
def test_key_types(name, rowid):
    pk = _columns(DDL[name])["id"]
    assert ("BIGINT UNSIGNED" in pk) == rowid
    assert "PRIMARY KEY" in pk


@pytest.mark.parametrize(
    "name,col,parent",
    [
        ("approval_policies", "account_id", "accounts"),
        ("source_precedence", "account_id", "accounts"),
        ("reconciliation_decisions", "approval_policy_id", "approval_policies"),
        ("ingest_receipts", "approval_ref", "reconciliation_decisions"),
        ("canonical_generations", "account_id", "accounts"),
        ("canonical_generations", "snapshot_id", "account_snapshots"),
        ("canonical_generations", "receipt_id", "ingest_receipts"),
        ("source_lineage", "receipt_id", "ingest_receipts"),
        ("legacy_import_runs", "receipt_id", "ingest_receipts"),
        ("valuation_runs", "generation_id", "canonical_generations"),
        ("valuation_components", "run_id", "valuation_runs"),
        ("valuation_components", "account_id", "accounts"),
        ("valuation_components", "instrument_id", "instruments"),
        ("valuation_components", "fx_reference_id", "fx_references"),
    ],
)
def test_foreign_keys(name, col, parent):
    assert (
        f"CONSTRAINT fk_{name}_{col} FOREIGN KEY (owner_id, {col}) "
        f"REFERENCES {parent} (owner_id, id)" in DDL[name]
    )
    parents = {**FACT_DDL, **DDL, **{t.name: t.ddl for t in mc.TABLES}}
    assert f"UNIQUE KEY uq_{parent}_owner_id (owner_id, id)" in parents[parent]


def test_fk_column_types_match_parent_id():
    parents = {**FACT_DDL, **DDL, **{t.name: t.ddl for t in mc.TABLES}}
    for t in mp.NEW_TABLES:
        for col, parent in re.findall(
            r"FOREIGN KEY \(owner_id, (\w+)\) REFERENCES (\w+) \(owner_id, id\)",
            t.ddl,
        ):
            child = _columns(t.ddl)[col].replace(" NOT NULL", "").replace(" NULL", "")
            par = (
                _columns(parents[parent])["id"]
                .split(" NOT NULL")[0]
                .split(" PRIMARY")[0]
            )
            assert child.split(" GENERATED")[0].strip() == par.strip(), (t.name, col)


def test_unique_keys_match_design():
    want = {
        "approval_policies": "(owner_id, account_scope, resource, effective_from)",
        "source_precedence": "(account_id, resource, effective_from)",
        "ingest_receipts": "(owner_id, target, candidate_sha256)",
        "canonical_generations": "(account_id, resource, generation_no)",
        "privacy_classifications": "(subject_table, subject_ref)",
        "legacy_import_runs": "(legacy_table, max_legacy_id, checksum)",
        "fx_references": "(owner_id, base, quote, source, as_of)",
        "valuation_components": "(run_id, account_id, instrument_scope, component, currency)",
    }
    for name, cols in want.items():
        assert re.search(rf"UNIQUE KEY \w+\s*{re.escape(cols)}", DDL[name]), name
    assert "(account_id, resource, effective_marker)" in DDL["canonical_generations"]
    assert "effective_marker TINYINT NULL" in DDL["canonical_generations"]
    assert "effective_marker = 1" in DDL["canonical_generations"]


def test_nullable_unique_columns_use_generated_non_null_scope():
    for name, col in (
        ("approval_policies", "account"),
        ("valuation_components", "instrument"),
    ):
        cols = _columns(DDL[name])
        assert "GENERATED ALWAYS AS (COALESCE(" in cols[f"{col}_scope"]
        assert "STORED NOT NULL" in cols[f"{col}_scope"]
        assert cols[f"{col}_id"].endswith(" NULL")


def test_decimals_are_design_types_and_states_paired():
    dec = {
        n: {c: t for c, t in _columns(d).items() if t.startswith("DECIMAL")}
        for n, d in DDL.items()
    }
    assert dec["fx_references"] == {"rate": "DECIMAL(24,12) NOT NULL"}
    assert dec["valuation_components"] == {"amount": "DECIMAL(24,8) NULL"}
    assert all(not v for n, v in dec.items() if n not in dec_tables())
    cols = _columns(DDL["valuation_components"])
    assert "amount_state" in cols
    assert "ck_valuation_components_amount_state CHECK" in DDL["valuation_components"]
    assert "unvalued_reason" in cols


def dec_tables():
    return {"fx_references", "valuation_components"}


def test_no_float_double_anywhere():
    for ddl in DDL.values():
        assert not re.search(r"\b(FLOAT|DOUBLE|REAL)\b", ddl, re.I)


def test_currency_is_char3_never_defaulted():
    for name, cols in (
        ("fx_references", ("base", "quote")),
        ("valuation_components", ("currency",)),
    ):
        for c in cols:
            assert _columns(DDL[name])[c] == "CHAR(3) CHARACTER SET ascii NOT NULL"


def test_enums_follow_design():
    assert (
        "'manual','auto_within_tolerance','auto_source_cancellation') NOT NULL "
        "DEFAULT 'manual'" in DDL["approval_policies"]
    )
    assert "'accepted','rejected','deferred'" in DDL["reconciliation_decisions"]
    assert "'owner','auto_policy'" in DDL["reconciliation_decisions"]
    assert (
        "'committed','rejected','failed','archived','erased'" in DDL["ingest_receipts"]
    )
    assert (
        "'private_no_model','status_only','public_reference'"
        in DDL["privacy_classifications"]
    )
    assert "DEFAULT 'private_no_model'" in DDL["privacy_classifications"]
    assert "'broker_reported','local_marked'" in DDL["valuation_runs"]
    assert "'broker','fmp_cached','manual'" in DDL["valuation_components"]
    assert "record_counts JSON NOT NULL" in DDL["ingest_receipts"]


# --- deferred FKs ------------------------------------------------------------
DEFERRED = [
    ("realized_lots", "generation_id", "canonical_generations"),
    ("activity_revisions", "generation_id", "canonical_generations"),
    ("order_observations", "generation_id", "canonical_generations"),
    ("activity_source_links", "decision_id", "reconciliation_decisions"),
    ("transfer_links", "decision_id", "reconciliation_decisions"),
    ("account_source_links", "decision_id", "reconciliation_decisions"),
]


def test_every_deferred_fact_column_gets_an_fk_after_its_parent():
    assert list(mp.DEFERRED_FKS) == DEFERRED
    names = [t.name for t in mp.TABLES]
    for table, col, parent in DEFERRED:
        # column exists in the facts (or core) DDL and is still FK-less there
        ddl = FACT_DDL.get(table) or CORE_DDL[table]
        assert col in _columns(ddl)
        assert f"FOREIGN KEY (owner_id, {col})" not in ddl
        alter = next(t for t in mp.TABLES if t.name == f"fk_{table}_{col}")
        assert alter.ddl == (
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_{col} "
            f"FOREIGN KEY (owner_id, {col}) REFERENCES {parent} (owner_id, id)"
        )
        assert alter.guard is not None
        assert "information_schema.TABLE_CONSTRAINTS" in alter.guard[0]
        assert alter.guard[1] == (table, f"fk_{table}_{col}")
        assert names.index(alter.name) > names.index(parent)


def test_all_fact_generation_and_decision_columns_are_covered():
    for table, ddl in FACT_DDL.items():
        for col in ("generation_id", "decision_id"):
            if col in _columns(ddl):
                assert (table, col) in {(a, b) for a, b, _ in DEFERRED}


def test_apply_adds_missing_fks_and_skips_existing_ones():
    conn = Conn(applied={tuple(FACTS)})
    assert _run(conn) == 0
    alters = [s for s in conn.sql() if s.startswith("ALTER TABLE")]
    assert len(alters) == len(DEFERRED)
    # second (partial-failure style) run: pretend version row missing but FKs exist
    conn.applied = {tuple(FACTS)}
    conn.log.clear()
    assert _run(conn) == 0
    assert not [s for s in conn.sql() if s.startswith("ALTER TABLE")]
    assert any("information_schema" in s.lower() for s in conn.sql())


def test_fk_check_is_scoped_to_database_table_and_constraint():
    conn = Conn(applied={tuple(FACTS)})
    _run(conn)
    checks = [(s, p) for s, p in conn.log if "TABLE_CONSTRAINTS" in s]
    assert len(checks) == len(DEFERRED)
    assert all("CONSTRAINT_SCHEMA = DATABASE()" in s for s, _ in checks)
    assert checks[0][1] == ("realized_lots", "fk_realized_lots_generation_id")


# --- ordering, prerequisite, refusal -----------------------------------------
def test_declares_facts_prerequisite():
    assert mp.MIGRATION.requires == ((mf.MIGRATION_NAME, mf.MIGRATION_VERSION),)
    assert mp.MIGRATION_NAME == "portfolio_publication"


def test_apply_aborts_without_facts_and_runs_no_ddl(capsys):
    conn = Conn()
    assert mp.run(["--apply", "--yes"], connect=lambda _d: conn) == 2
    assert "portfolio_facts" in capsys.readouterr().out
    assert not _ddl(conn)


def test_apply_after_facts_creates_everything_and_second_apply_noops():
    conn = Conn(applied={tuple(FACTS)})
    assert _run(conn) == 0
    created = [s for s in _ddl(conn) if s.startswith("CREATE")]
    assert len(created) == len(EXPECTED)
    assert (mp.MIGRATION_NAME, mp.MIGRATION_VERSION) in conn.applied
    conn.log.clear()
    assert _run(conn) == 0
    assert not _ddl(conn)


def test_dry_run_prints_ddl_and_never_connects(capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mp.run([], connect=boom) == 0
    out = capsys.readouterr().out
    for name in EXPECTED:
        assert f"CREATE TABLE IF NOT EXISTS {name} (" in out
    assert "ADD CONSTRAINT fk_realized_lots_generation_id" in out
    assert "dry run" in out


@pytest.mark.parametrize(
    "db",
    ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache", "other"],
)
def test_refuses_forbidden_targets(db, capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mp.run(["--apply", "--yes", "--database", db], connect=boom) == 2
    assert "refused" in capsys.readouterr().out


def test_apply_aborts_when_connected_to_wrong_database():
    conn = Conn(applied={tuple(FACTS)}, db="openbb_fmp_cache_test")
    assert mp.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 2
    assert not _ddl(conn)


def test_no_destructive_statements():
    for t in mp.TABLES:
        assert not re.search(r"\b(DROP|DELETE|TRUNCATE|UPDATE|INSERT)\b", t.ddl, re.I)
        assert "openbb_fmp_cache" not in t.ddl


# --- grants ------------------------------------------------------------------
def _grants():
    return [ln for ln in mp.grants_sql().splitlines() if ln.startswith("GRANT")]


def test_emit_grants_prints_text_only(capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mp.run(["--emit-grants"], connect=boom) == 0
    out = capsys.readouterr().out
    assert "CREATE ROLE IF NOT EXISTS" in out and "GRANT" in out
    assert "CREATE TABLE" not in out


def test_grants_are_least_privilege():
    text = mp.grants_sql()
    assert "DELETE" not in text and "GRANT OPTION" not in text and "*.*" not in text
    assert "openbb_fmp_cache" not in text
    assert not re.search(r"sync_writer|fmp|widget|ai_service", text.split("\n", 2)[2])
    for ln in _grants():
        assert re.match(
            r"GRANT [A-Z (),_a-z]+ ON openbb_portfolio\.\w+ TO 'pdp_\w+';", ln
        )


def test_publisher_grants():
    pub = [ln for ln in _grants() if "'pdp_publisher'" in ln]
    for t in (
        "ingest_receipts",
        "canonical_generations",
        "source_lineage",
        "valuation_runs",
    ):
        assert (
            f"GRANT SELECT, INSERT ON openbb_portfolio.{t} TO 'pdp_publisher';" in pub
        )
    assert (
        "GRANT UPDATE (effective_marker, superseded_at) ON "
        "openbb_portfolio.canonical_generations TO 'pdp_publisher';"
    ) in pub
    assert (
        "GRANT SELECT ON openbb_portfolio.approval_policies TO 'pdp_publisher';" in pub
    )
    assert [ln for ln in pub if "UPDATE" in ln and "(effective_marker" not in ln] == []
    assert not [ln for ln in pub if "INSERT" in ln and "source_precedence" in ln]
    assert not [ln for ln in pub if "INSERT" in ln and "approval_policies" in ln]
    # the publisher never writes decisions; pdp_reconciler does (#1606)
    assert not [ln for ln in pub if "INSERT" in ln and "decisions" in ln]


def test_importer_owner_reader_grants():
    imp = [ln for ln in _grants() if "'pdp_legacy_importer'" in ln]
    assert any("legacy_import_runs" in ln for ln in imp)
    assert not any("UPDATE" in ln or "decisions" in ln for ln in imp)
    own = [ln for ln in _grants() if "'pdp_owner_control'" in ln]
    assert (
        "GRANT SELECT, INSERT, UPDATE ON openbb_portfolio.source_precedence "
        "TO 'pdp_owner_control';" in own
    )
    # approval_policies: no table-level UPDATE, so a re-run can never widen what
    # migrate_auto_publish narrowed (#1578). Only the end column exists here;
    # migrate_auto_publish adds ended_reason and grants UPDATE on both.
    policy_grants = [ln for ln in own if ".approval_policies " in ln]
    assert policy_grants == [
        "GRANT SELECT, INSERT ON openbb_portfolio.approval_policies "
        "TO 'pdp_owner_control';",
        "GRANT UPDATE (effective_to) ON openbb_portfolio.approval_policies "
        "TO 'pdp_owner_control';",
    ]
    # decisions are append-only for the owner role (#1611): no UPDATE, and the
    # INSERT is column-restricted to the mapping repository's columns, never the
    # owner review column or an approval policy (#1571)
    decision_grants = [ln for ln in own if ".reconciliation_decisions " in ln]
    assert decision_grants == [
        "GRANT SELECT ON openbb_portfolio.reconciliation_decisions "
        "TO 'pdp_owner_control';",
        "GRANT INSERT (id, owner_id, candidate_ref, compared_source_kind, "
        "discrepancy_class, outcome, decided_by, decided_at, policy_epoch) ON "
        "openbb_portfolio.reconciliation_decisions TO 'pdp_owner_control';",
    ]
    assert (
        "GRANT SELECT ON openbb_portfolio.ingest_receipts TO 'pdp_owner_control';"
        in own
    )
    rdr = [ln for ln in _grants() if "'pdp_reader'" in ln]
    assert all(ln.startswith("GRANT SELECT ON") for ln in rdr)
    assert not any("ingest_receipts" in ln or "decisions" in ln for ln in rdr)


def test_grants_only_name_this_migrations_tables():
    for ln in _grants():
        assert re.search(r"openbb_portfolio\.(\w+)", ln).group(1) in mp.NEW_TABLE_NAMES


def test_phase_helpers_split_roles_and_tables():
    assert "GRANT" not in mp.roles_sql()
    assert "CREATE ROLE" not in mp.table_grants_sql()
    # the shared helper owns the phase split (no per-module connection wrapper)
    assert mp.MIGRATION.grants is mp.roles_sql
    assert mp.MIGRATION.table_grants is mp.table_grants_sql
    assert not hasattr(mp, "_GuardedConnection")
    assert not hasattr(mp, "_GuardedCursor")


def test_emit_grants_tables_phase_only(capsys):
    assert mp.run(["--emit-grants=tables"], connect=lambda _d: 1 / 0) == 0
    out = capsys.readouterr().out
    assert "CREATE ROLE" not in out and "'pdp_publisher'" in out


TRIGGERS = {t.name: t for t in mp.TRIGGERS}


def test_auto_policy_decisions_need_an_auto_policy_of_the_same_owner():
    for event in ("INSERT", "UPDATE"):
        ddl = TRIGGERS[f"trg_reconciliation_decisions_auto_b{event[0].lower()}"].ddl
        assert f"BEFORE {event} ON reconciliation_decisions" in ddl
        assert "NEW.decided_by = 'auto_policy'" in ddl
        assert "p.owner_id = NEW.owner_id" in ddl
        assert "p.id = NEW.approval_policy_id" in ddl
        # held rows need no policy; a source cancellation needs its own opt-in
        # mode; every other auto row needs auto_within_tolerance (#1606)
        assert "NEW.outcome <> 'deferred'" in ddl
        assert (
            "p.mode = (CASE WHEN NEW.outcome = 'rejected' AND NEW.discrepancy_class "
            "= 'cancelled_at_source' THEN 'auto_source_cancellation' ELSE "
            "'auto_within_tolerance' END)"
        ) in ddl
        assert "SIGNAL SQLSTATE '45000'" in ddl


def test_publication_evidence_refuses_updates():
    for table in ("source_lineage", "legacy_import_runs"):
        ddl = TRIGGERS[f"trg_{table}_bu"].ddl
        assert f"BEFORE UPDATE ON {table}" in ddl
        assert "OLD." not in ddl and "NEW." not in ddl


def test_triggers_are_guarded_and_run_after_tables_and_fks():
    names = [t.name for t in mp.MIGRATION.tables]
    first_trigger = names.index(mp.TRIGGERS[0].name)
    assert first_trigger == len(mp.NEW_TABLES) + len(mp.DEFERRED_FKS)
    for t in mp.TRIGGERS:
        assert t.guard is not None and t.guard[1] == (t.name,)


def test_migrator_selects_only_columns_the_auto_policy_trigger_reads():
    mig = [ln for ln in _grants() if "'pdp_migrator'" in ln]
    assert sorted(mig) == sorted(
        [
            "GRANT SELECT (id, owner_id, mode) ON openbb_portfolio.approval_policies "
            "TO 'pdp_migrator';",
            "GRANT SELECT (owner_id, decided_by, approval_policy_id, outcome, "
            "discrepancy_class) ON openbb_portfolio.reconciliation_decisions "
            "TO 'pdp_migrator';",
        ]
    )


def test_second_run_after_partial_failure_skips_existing_triggers():
    conn = Conn(applied={tuple(FACTS)})
    assert _run(conn) == 0
    conn.applied = {tuple(FACTS)}
    conn.log.clear()
    assert _run(conn) == 0
    assert not [s for s in conn.sql() if s.startswith("CREATE TRIGGER")]


def test_module_never_imports_fmp_cached():
    tree = ast.parse(inspect.getsource(mp))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not [a for a in node.names if "fmp_cached" in a.name]
        if isinstance(node, ast.ImportFrom):
            assert "fmp_cached" not in (node.module or "")

"""FS-012a canonical fact DDL: structure, ordering, refusal, grants."""

# ruff: noqa: D101, D102, D103, S608

from __future__ import annotations

import ast
import inspect
import re

import pytest
from portfolio_utils.portfolio_db import (
    _migrate as m,
    migrate_core as mc,
    migrate_facts as mf,
)

EXPECTED = {
    "account_snapshots",
    "balances",
    "position_snapshots",
    "open_lot_snapshots",
    "realized_lots",
    "activities",
    "activity_revisions",
    "activity_source_links",
    "transfer_links",
    "order_observations",
    "execution_observations",
    "lot_source_links",
}
NOT_HERE = {
    "ingest_receipts",
    "canonical_generations",
    "source_lineage",
    "privacy_classifications",
    "source_precedence",
    "reconciliation_decisions",
    "approval_policies",
    "legacy_import_runs",
}
DDL = {t.name: t.ddl for t in mf.TABLES}
MONEY, UNITS, PRICE, RATE = (
    "DECIMAL(24,8)",
    "DECIMAL(30,12)",
    "DECIMAL(24,10)",
    "DECIMAL(24,12)",
)


def _columns(ddl: str) -> dict[str, str]:
    cols = {}
    for raw in ddl.splitlines()[1:-1]:
        line = raw.strip().rstrip(",")
        if re.match(r"(CONSTRAINT|UNIQUE|INDEX|PRIMARY|KEY)\b", line):
            continue
        name, _, rest = line.partition(" ")
        cols[name.strip("`")] = rest
    return cols


def _decimals(name: str) -> dict[str, str]:
    return {c: t for c, t in _columns(DDL[name]).items() if t.startswith("DECIMAL")}


class Cur:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        self.conn.log.append(sql)
        s = sql.strip().upper()
        if s.startswith("SELECT DATABASE"):
            self._row = (self.conn.db,)
        elif s.startswith("SELECT 1 FROM SCHEMA_MIGRATIONS"):
            self._row = (1,) if tuple(params) in self.conn.applied else None
        elif s.startswith("INSERT INTO SCHEMA_MIGRATIONS"):
            self.conn.applied.add(tuple(params))

    def fetchone(self):
        return self._row


class Conn:
    def __init__(self, applied=(), db="openbb_portfolio"):
        self.applied = set(applied)
        self.db = db
        self.log: list[str] = []
        self.closed = False

    def cursor(self):
        return Cur(self)

    def commit(self):
        pass

    def close(self):
        self.closed = True


CORE = (mc.MIGRATION_NAME, mc.MIGRATION_VERSION)
FACTS = (mf.MIGRATION_NAME, mf.MIGRATION_VERSION)
quiet = lambda _s: None  # noqa: E731


# --- structure ---------------------------------------------------------------
def test_exact_fact_table_set_in_dependency_order():
    assert set(mf.TABLE_NAMES) == EXPECTED
    assert not (set(mf.TABLE_NAMES) & NOT_HERE)
    assert not (set(mf.TABLE_NAMES) & set(mc.TABLE_NAMES))
    o = list(mf.TABLE_NAMES)
    assert o.index("account_snapshots") < o.index("balances")
    assert o.index("account_snapshots") < o.index("position_snapshots")
    assert o.index("account_snapshots") < o.index("open_lot_snapshots")
    assert o.index("activities") < o.index("activity_revisions")
    assert o.index("activity_revisions") < o.index("activity_source_links")
    assert o.index("activities") < o.index("transfer_links")
    assert o.index("order_observations") < o.index("execution_observations")


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_idempotent_innodb_owner_scoped_with_owner_fk(name):
    ddl = DDL[name]
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {name} (")
    assert "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" in ddl
    assert "owner_id" in _columns(ddl)
    assert "NOT NULL" in _columns(ddl)["owner_id"]
    assert f"fk_{name}_owner FOREIGN KEY (owner_id) REFERENCES owners (id)" in ddl
    assert "created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)" in ddl


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_primary_keys_are_uuid_or_internal_rowid(name):
    pk = _columns(DDL[name])["id"]
    uuid = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY"
    rowid = "BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY"
    assert pk in (uuid, rowid)


def test_uuid_vs_rowid_split_follows_design():
    uuid_tables = {
        "account_snapshots",
        "activities",
        "activity_revisions",
        "transfer_links",
        "order_observations",
        "realized_lots",
    }
    for name in EXPECTED:
        is_uuid = _columns(DDL[name])["id"].startswith("CHAR(36)")
        assert is_uuid == (name in uuid_tables), name


@pytest.mark.parametrize(
    "name,col,fk_table",
    [
        ("account_snapshots", "account_id", "accounts"),
        ("balances", "snapshot_id", "account_snapshots"),
        ("position_snapshots", "snapshot_id", "account_snapshots"),
        ("position_snapshots", "instrument_id", "instruments"),
        ("open_lot_snapshots", "snapshot_id", "account_snapshots"),
        ("open_lot_snapshots", "instrument_id", "instruments"),
        ("realized_lots", "account_id", "accounts"),
        ("realized_lots", "instrument_id", "instruments"),
        ("activities", "account_id", "accounts"),
        ("activities", "instrument_id", "instruments"),
        ("activity_revisions", "activity_id", "activities"),
        ("activity_source_links", "activity_id", "activities"),
        ("activity_source_links", "revision_id", "activity_revisions"),
        ("transfer_links", "out_activity_id", "activities"),
        ("transfer_links", "in_activity_id", "activities"),
        ("order_observations", "account_id", "accounts"),
        ("order_observations", "instrument_id", "instruments"),
        ("execution_observations", "order_observation_id", "order_observations"),
    ],
)
def test_foreign_keys_to_core_and_facts(name, col, fk_table):
    assert (
        f"CONSTRAINT fk_{name}_{col} FOREIGN KEY (owner_id, {col}) "
        f"REFERENCES {fk_table} (owner_id, id)" in DDL[name]
    )


def test_every_fk_is_owner_scoped_and_parents_have_owner_id_key():
    """A row of owner B can never point at owner A's parent (composite FKs)."""
    every = {t.name: t.ddl for t in (*mc.TABLES, *mf.TABLES)}
    for name, ddl in DDL.items():
        for col, parent in re.findall(
            r"FOREIGN KEY \(([\w, ]+)\) REFERENCES (\w+)", ddl
        ):
            if parent == "owners":
                assert col == "owner_id", (name, col)
                continue
            assert col.startswith("owner_id, "), (name, col)
            assert (
                f"UNIQUE KEY uq_{parent}_owner_id (owner_id, id)" in every[parent]
            ), parent


def test_core_parents_exist_in_core_migration():
    for parent in ("owners", "accounts", "instruments"):
        assert parent in mc.TABLE_NAMES


def test_fk_types_match_parent_id_types():
    id_type = mc.ID
    for name, ddl in DDL.items():
        for col in re.findall(r"FOREIGN KEY \(owner_id, (\w+)\) REFERENCES (\w+)", ddl):
            parent = col[1]
            if parent in mc.TABLE_NAMES:
                assert _columns(ddl)[col[0]].startswith(id_type), (name, col)


def test_unique_keys_match_design():
    want = {
        "account_snapshots": "UNIQUE KEY uq_account_snapshots "
        "(account_id, resource, source_kind, candidate_sha256)",
        "balances": "UNIQUE KEY uq_balances (snapshot_id, component, currency)",
        "position_snapshots": "UNIQUE KEY uq_position_snapshots "
        "(snapshot_id, instrument_id, position_discriminator)",
        "activity_revisions": "UNIQUE KEY uq_activity_revisions "
        "(activity_id, revision_no)",
        "activity_source_links": "UNIQUE KEY uq_activity_source_links "
        "(source_key, revision_id)",
        "transfer_links": "UNIQUE KEY uq_transfer_links " "(out_activity_id, in_key)",
        "order_observations": "UNIQUE KEY uq_order_observations "
        "(account_id, remote_order_key, observed_revision)",
        "execution_observations": "UNIQUE KEY uq_execution_observations "
        "(order_observation_id, executed_at, source_ref)",
        "open_lot_snapshots": "UNIQUE KEY uq_open_lot_snapshots "
        "(snapshot_id, instrument_id, lot_key)",
        "lot_source_links": "UNIQUE KEY uq_lot_source_links (lot_table, source_key)",
    }
    for name, key in want.items():
        assert key in DDL[name], name
    assert (
        "INDEX idx_activities_account_trade_date (account_id, trade_date)"
        in DDL["activities"]
    )
    assert (
        "INDEX idx_realized_lots_account_sold (account_id, date_sold)"
        in DDL["realized_lots"]
    )


def test_no_unique_key_contains_float_or_quantity():
    for name, ddl in DDL.items():
        for key in re.findall(r"UNIQUE KEY \w+ \(([^)]*)\)", ddl):
            for raw in key.split(","):
                col = raw.strip()
                assert "DOUBLE" not in _columns(ddl).get(col, ""), (name, col)
                assert col not in {"units", "quantity", "amount", "price"}, (name, col)


# --- decimals ---------------------------------------------------------------
@pytest.mark.parametrize(
    "name,expected",
    [
        (
            "balances",
            {"amount": MONEY},
        ),
        (
            "position_snapshots",
            {
                "units": UNITS,
                "price": PRICE,
                "market_value": MONEY,
                "cost_basis_total": MONEY,
                "cost_basis_per_unit": PRICE,
            },
        ),
        (
            "activity_revisions",
            {
                "units": UNITS,
                "price": PRICE,
                "amount": MONEY,
                "fee": MONEY,
                "commission": MONEY,
                "accrued_interest": MONEY,
                "fx_rate": RATE,
            },
        ),
        (
            "order_observations",
            {
                "total_quantity": UNITS,
                "open_quantity": UNITS,
                "filled_quantity": UNITS,
                "canceled_quantity": UNITS,
                "execution_price": PRICE,
                "limit_price": PRICE,
                "stop_price": PRICE,
            },
        ),
        (
            "execution_observations",
            {"units": UNITS, "price": PRICE, "fee": MONEY},
        ),
        (
            "open_lot_snapshots",
            {
                "quantity": UNITS,
                "cost_basis_total": MONEY,
                "cost_per_unit": PRICE,
                "current_value": MONEY,
                "unrealized_gain": MONEY,
            },
        ),
        (
            "realized_lots",
            {
                "quantity": UNITS,
                "proceeds": MONEY,
                "cost_basis": MONEY,
                "gain": MONEY,
                "wash_disallowed": MONEY,
            },
        ),
    ],
)
def test_exact_decimal_scales(name, expected):
    got = {c: t.split()[0] for c, t in _decimals(name).items()}
    assert got == expected


def test_no_float_or_double_or_bare_decimal_anywhere():
    for name, ddl in DDL.items():
        assert not re.search(r"\b(FLOAT|DOUBLE|REAL)\b", ddl), name
        assert not re.search(r"DECIMAL(?!\()", ddl), name
        for t in _decimals(name).values():
            assert t.split()[0] in {MONEY, UNITS, PRICE, RATE}, name


def test_currency_is_char3_ascii_never_defaulted():
    for name, ddl in DDL.items():
        cols = _columns(ddl)
        for col in ("currency",):
            if col in cols:
                assert cols[col].startswith("CHAR(3) CHARACTER SET ascii NOT NULL")
                assert "DEFAULT" not in cols[col]


# --- paired states ------------------------------------------------------------
STATE_ENUM = "ENUM('value','null','absent','unsupported')"  # data-model 1.1 VSTATE


def test_every_nullable_decimal_has_a_paired_state_and_check():
    for name in EXPECTED:
        cols = _columns(DDL[name])
        for col, typ in _decimals(name).items():
            if "NOT NULL" in typ:
                continue
            st = f"{col}_state"
            assert st in cols, (name, col)
            assert cols[st].startswith(STATE_ENUM + " NOT NULL"), (name, st)
            assert f"CONSTRAINT ck_{name}_{col}_state CHECK" in DDL[name], (name, col)


def test_state_check_ties_value_presence_to_state():
    ddl = DDL["balances"]
    # single zero representation: zero is state 'value' with 0 (as in the mirror)
    assert "CHECK ((amount_state = 'value') = (amount IS NOT NULL))" in ddl
    assert "'zero'" not in "".join(DDL.values())


def test_required_decimals_have_no_state():
    cols = _columns(DDL["realized_lots"])
    assert "proceeds_state" not in cols and "quantity_state" not in cols
    assert "NOT NULL" in cols["proceeds"] and "NOT NULL" in cols["quantity"]


# --- as-known-at + complete-empty ---------------------------------------------
def test_as_known_at_columns_on_evidence_tables():
    for name in (
        "account_snapshots",
        "activity_revisions",
        "order_observations",
        "realized_lots",
    ):
        cols = _columns(DDL[name])
        assert cols["valid_as_of"].startswith("DATETIME(6) NOT NULL"), name
        assert cols["observed_at"].startswith("DATETIME(6) NOT NULL"), name


def test_as_known_at_indexes():
    assert (
        "INDEX idx_account_snapshots_asof (account_id, resource, valid_as_of, observed_at)"
        in DDL["account_snapshots"]
    )
    assert (
        "INDEX idx_activity_revisions_asof (activity_id, valid_as_of, observed_at)"
        in DDL["activity_revisions"]
    )


def test_snapshot_header_supports_complete_empty_and_count():
    ddl = DDL["account_snapshots"]
    cols = _columns(ddl)
    assert (
        "ENUM('complete','complete_empty','partial','legacy_unverified') NOT NULL"
        in cols["completeness"]
    )
    assert cols["row_count"].startswith("INT")
    assert "NOT NULL" in cols["row_count"]
    assert "ENUM('positions','balances','open_lots')" in cols["resource"]
    assert "CHAR(64) CHARACTER SET ascii NOT NULL" in cols["candidate_sha256"]
    assert (
        "CONSTRAINT ck_account_snapshots_empty CHECK "
        "(completeness <> 'complete_empty' OR row_count = 0)" in ddl
    )
    # children reference the header, so an empty parent can exist alone
    assert "CHECK (row_count >= 0)" in ddl
    assert "CHECK (completeness <> 'complete' OR row_count > 0)" in ddl


def test_children_of_complete_empty_header_rejected_by_trigger():
    trig = {t.name: t for t in mf.TRIGGERS}
    for child in ("balances", "position_snapshots", "open_lot_snapshots"):
        t = trig[f"trg_{child}_empty_header"]
        assert t.ddl.startswith(
            f"CREATE TRIGGER trg_{child}_empty_header BEFORE INSERT ON {child}"
        )
        assert "completeness = 'complete_empty'" in t.ddl
        assert "SIGNAL SQLSTATE '45000'" in t.ddl
        assert t.guard is not None and "information_schema.TRIGGERS" in t.guard[0]


def test_committed_evidence_refuses_updates_without_reading_columns():
    trig = {t.name: t for t in mf.TRIGGERS}
    for table in mf.IMMUTABLE_TABLES:
        ddl = trig[f"trg_{table}_bu"].ddl
        assert f"BEFORE UPDATE ON {table}" in ddl
        # the definer (pdp_migrator) never needs SELECT on financial columns
        assert "OLD." not in ddl and "NEW." not in ddl
    assert "activities" not in mf.IMMUTABLE_TABLES  # status moves (column grant)
    assert "realized_lots" not in mf.IMMUTABLE_TABLES


def test_migration_runs_tables_then_triggers():
    names = [t.name for t in mf.MIGRATION.tables]
    assert names == [*mf.TABLE_NAMES, *(t.name for t in mf.TRIGGERS)]
    for child in ("balances", "position_snapshots", "open_lot_snapshots"):
        assert "snapshot_id" in _columns(DDL[child])


def test_activity_status_and_revision_model():
    cols = _columns(DDL["activities"])
    assert "ENUM('staged','effective','superseded','rejected')" in cols["status"]
    assert "effective_revision_id" in cols
    assert cols["effective_revision_id"].startswith("CHAR(36)")
    assert "NULL" in cols["effective_revision_id"]
    assert "NOT NULL" not in cols["effective_revision_id"]
    assert cols["trade_date"].startswith("DATE NOT NULL")
    rev = _columns(DDL["activity_revisions"])
    assert "supersedes_revision_id" in rev and "generation_id" in rev
    assert rev["description"].startswith("VARCHAR(255) NULL")


def test_position_snapshots_discriminator_and_cash_flags():
    cols = _columns(DDL["position_snapshots"])
    assert "ENUM('position','legacy_lot_row')" in cols["row_kind"]
    assert "ENUM('yes','no','unresolved')" in cols["counted_in_cash"]
    assert "position_discriminator" in cols


def test_lot_acquired_date_nullable_and_orders_have_state_enum():
    assert "NOT NULL" not in _columns(DDL["open_lot_snapshots"])["acquired_date"]
    assert "NOT NULL" not in _columns(DDL["realized_lots"])["date_acquired"]
    assert "ENUM('ST','LT','')" in _columns(DDL["open_lot_snapshots"])["term"]
    assert "ENUM('open','realized')" in _columns(DDL["lot_source_links"])["lot_table"]


def test_transfer_state_and_evidence():
    cols = _columns(DDL["transfer_links"])
    assert "ENUM('matched','unmatched','rejected')" in cols["state"]
    assert cols["evidence"].startswith("JSON")
    assert "NOT NULL" not in cols["in_activity_id"]


def test_transfer_links_dedupe_unmatched_and_refuse_self_links():
    ddl = DDL["transfer_links"]
    cols = _columns(ddl)
    assert "GENERATED ALWAYS AS (COALESCE(in_activity_id, '')) STORED NOT NULL" in (
        cols["in_key"]
    )
    assert "UNIQUE KEY uq_transfer_links (out_activity_id, in_key)" in ddl
    assert "CHECK (out_activity_id <> in_activity_id)" in ddl


def test_deferred_fks_to_publication_tables_not_created():
    # generation_id/decision_id point at FS-012b tables: no FK here.
    for ddl in DDL.values():
        assert "canonical_generations" not in ddl
        assert "reconciliation_decisions" not in ddl


def test_no_destructive_or_legacy_statements():
    for ddl in DDL.values():
        assert not re.search(r"\b(DROP|ALTER|TRUNCATE|DELETE)\b", ddl, re.I)
        assert "openbb_fmp_cache" not in ddl


# --- ordering after core --------------------------------------------------------
def test_migration_declares_core_prerequisite():
    assert mf.MIGRATION.requires == (CORE,)
    assert mf.MIGRATION_VERSION and mf.MIGRATION.version == mf.MIGRATION_VERSION


def test_apply_aborts_clearly_when_core_missing():
    conn = Conn()
    lines: list[str] = []
    rc = mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=lines.append)
    assert rc == 2
    assert any("portfolio_core" in ln and "not applied" in ln for ln in lines)
    ddl = [s for s in conn.log if re.match(r"\s*(CREATE|ALTER)\b", s, re.I)]
    assert all("schema_migrations" in s for s in ddl), ddl
    assert not [s for s in conn.log if s.upper().startswith("INSERT")]
    assert FACTS not in conn.applied
    assert conn.closed


def test_apply_aborts_when_core_present_at_other_version():
    conn = Conn(applied={("portfolio_core", "0")})
    assert mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 2
    assert FACTS not in conn.applied


def test_apply_after_core_creates_all_tables_and_records_version():
    conn = Conn(applied={CORE})
    assert mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 0
    creates = [s for s in conn.log if s.startswith("CREATE TABLE IF NOT EXISTS")]
    assert len(creates) == len(EXPECTED) + 1  # + schema_migrations
    assert FACTS in conn.applied
    assert conn.closed


def test_second_apply_is_noop():
    conn = Conn(applied={CORE})
    assert mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 0
    mark = len(conn.log)
    assert mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 0
    assert not [s for s in conn.log[mark:] if "balances" in s]


def test_core_check_precedes_any_fact_ddl():
    conn = Conn(applied={CORE})
    mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet)
    first_core_check = next(
        i for i, s in enumerate(conn.log) if s.startswith("SELECT 1 FROM schema")
    )
    first_fact = next(i for i, s in enumerate(conn.log) if "account_snapshots" in s)
    assert first_core_check < first_fact


def test_helper_requires_default_is_backward_compatible():
    mig = m.Migration(name="x", version="1", tables=())
    assert mig.requires == ()


# --- dry run and refusal -----------------------------------------------------------
def test_dry_run_prints_ddl_and_never_connects(capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mf.run([], connect=boom) == 0
    out = capsys.readouterr().out
    assert "target database: openbb_portfolio" in out
    for name in EXPECTED:
        assert f"CREATE TABLE IF NOT EXISTS {name} (" in out
    assert "dry run" in out


@pytest.mark.parametrize(
    "db", ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache", "x"]
)
def test_refuses_forbidden_targets(db, capsys):
    def boom(_db):
        raise AssertionError("connect called")

    assert mf.run(["--database", db, "--apply", "--yes"], connect=boom) == 2
    assert "refused" in capsys.readouterr().out


def test_apply_aborts_when_connected_to_wrong_database():
    conn = Conn(applied={CORE}, db="openbb_fmp_cache_test")
    assert mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=quiet) == 2
    assert not [s for s in conn.log if s.upper().startswith(("CREATE", "INSERT"))]


# --- grants -------------------------------------------------------------------------
def _grant_lines():
    return [ln for ln in mf.grants_sql().splitlines() if ln.startswith("GRANT")]


def test_emit_grants_prints_grant_text_only(capsys):
    assert mf.run(["--emit-grants"], connect=lambda _d: 1 / 0) == 0
    out = capsys.readouterr().out
    assert "GRANT SELECT" in out and "CREATE TABLE" not in out


def test_grants_are_least_privilege():
    text = mf.grants_sql()
    assert not re.search(r"\bDELETE\b", text)
    assert "GRANT OPTION" not in text
    assert "*.*" not in text
    assert "openbb_fmp_cache" not in text
    assert not re.search(r"fmp|\bai\b|widget", text, re.I)
    for line in _grant_lines():
        assert " TO 'pdp_" in line and "ON openbb_portfolio." in line


def test_grants_cover_only_fact_tables():
    named = set(re.findall(r"openbb_portfolio\.(\w+)", mf.grants_sql()))
    named -= {"*"}
    assert named <= EXPECTED
    for core in mc.TABLE_NAMES:
        assert core not in named


def test_reader_selects_every_fact_table_only():
    reader = [ln for ln in _grant_lines() if "TO 'pdp_reader'" in ln]
    assert all(ln.startswith("GRANT SELECT ON") for ln in reader)
    assert {re.search(r"portfolio\.(\w+)", ln).group(1) for ln in reader} == EXPECTED


def test_publisher_inserts_and_column_updates_activities_only():
    pub = [ln for ln in _grant_lines() if "TO 'pdp_publisher'" in ln]
    upd = [ln for ln in pub if "UPDATE" in ln]
    assert upd == [
        "GRANT UPDATE (status, effective_revision_id) ON "
        "openbb_portfolio.activities TO 'pdp_publisher';"
    ]
    inserted = {
        re.search(r"portfolio\.(\w+)", ln).group(1)
        for ln in pub
        if ln.startswith("GRANT SELECT, INSERT ON")
    }
    assert inserted == EXPECTED


def test_legacy_importer_cannot_write_provider_only_tables():
    imp = [ln for ln in _grant_lines() if "TO 'pdp_legacy_importer'" in ln]
    tables = {re.search(r"portfolio\.(\w+)", ln).group(1) for ln in imp}
    assert tables.isdisjoint(
        {"balances", "transfer_links", "order_observations", "execution_observations"}
    )
    assert {"position_snapshots", "activities", "open_lot_snapshots"} <= tables
    assert all("UPDATE" not in ln for ln in imp)


def test_owner_control_has_read_only_on_facts():
    own = [ln for ln in _grant_lines() if "TO 'pdp_owner_control'" in ln]
    assert own and all(ln.startswith("GRANT SELECT ON") for ln in own)


def test_sync_writer_gets_nothing_on_facts():
    assert not [ln for ln in _grant_lines() if "pdp_sync_writer" in ln]


def test_module_never_imports_fmp_cached():
    for mod in (mf, inspect.getmodule(m.run_migration)):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not [a for a in node.names if "fmp_cached" in a.name]
            if isinstance(node, ast.ImportFrom):
                assert "fmp_cached" not in (node.module or "")


def test_grant_phases_split_roles_before_and_tables_after_apply(capsys):
    assert mf.MIGRATION.grants is mf.roles_sql
    assert mf.MIGRATION.table_grants is mf.table_grants_sql
    roles, tables = mf.roles_sql(), mf.table_grants_sql()
    assert "CREATE ROLE" in roles and "GRANT" not in roles
    assert "CREATE ROLE" not in tables and "GRANT SELECT" in tables
    assert mf.run(["--emit-grants=tables"], connect=lambda _d: 1 / 0) == 0
    out = capsys.readouterr().out
    assert "CREATE ROLE" not in out and "pdp_reader" in out


def test_migrator_gets_only_the_columns_its_triggers_read():
    """Triggers run as their definer (pdp_migrator), which must SELECT what they read."""
    mig = [ln for ln in _grant_lines() if "TO 'pdp_migrator'" in ln]
    assert sorted(mig) == sorted(
        [
            "GRANT SELECT (id, completeness) ON openbb_portfolio.account_snapshots "
            "TO 'pdp_migrator';",
            *(
                f"GRANT SELECT (snapshot_id) ON openbb_portfolio.{t} TO 'pdp_migrator';"
                for t in ("balances", "position_snapshots", "open_lot_snapshots")
            ),
        ]
    )

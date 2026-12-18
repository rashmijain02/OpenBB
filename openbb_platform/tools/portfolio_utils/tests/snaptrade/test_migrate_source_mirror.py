"""FS-010 (#1550): openbb_snaptrade_cache source-mirror DDL migration tests.

SQL-text and fake-cursor assertions only: no real MySQL, no network.
"""

# pylint: disable=redefined-outer-name,protected-access
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm

TARGET = "openbb_snaptrade_cache"

EXPECTED_TABLES = {
    "source_connections",
    "source_accounts",
    "source_account_aliases",
    "source_instruments",
    "source_snapshot_batches",
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
    "source_transactions",
    "source_order_observations",
    "source_payloads",
    "source_payload_observations",
    "source_fetch_coverage",
    "source_sync_runs",
    "source_capabilities",
}

# (table, column) -> exact DECIMAL(p,s) from data-model.md 1.1
DECIMALS = {
    ("source_balance_snapshots", "amount"): "DECIMAL(24,8)",
    ("source_position_snapshots", "units"): "DECIMAL(30,12)",
    ("source_position_snapshots", "price"): "DECIMAL(24,10)",
    ("source_position_snapshots", "cost_basis_reported"): "DECIMAL(24,10)",
    ("source_tax_lot_snapshots", "quantity"): "DECIMAL(30,12)",
    ("source_tax_lot_snapshots", "purchased_price"): "DECIMAL(24,10)",
    ("source_tax_lot_snapshots", "cost_basis"): "DECIMAL(24,8)",
    ("source_tax_lot_snapshots", "current_value"): "DECIMAL(24,8)",
    ("source_transactions", "units"): "DECIMAL(30,12)",
    ("source_transactions", "price"): "DECIMAL(24,10)",
    ("source_transactions", "amount"): "DECIMAL(24,8)",
    ("source_transactions", "fee"): "DECIMAL(24,8)",
    ("source_transactions", "fx_rate"): "DECIMAL(24,12)",
    ("source_order_observations", "total_quantity"): "DECIMAL(30,12)",
    ("source_order_observations", "filled_quantity"): "DECIMAL(30,12)",
    ("source_order_observations", "canceled_quantity"): "DECIMAL(30,12)",
    ("source_order_observations", "open_quantity"): "DECIMAL(30,12)",
    ("source_order_observations", "execution_price"): "DECIMAL(24,10)",
    ("source_order_observations", "limit_price"): "DECIMAL(24,10)",
    ("source_order_observations", "stop_price"): "DECIMAL(24,10)",
}

# table -> unique keys as ordered column tuples (data-model.md 2.x "Keys")
UNIQUES = {
    "source_connections": [
        ("binding_id", "remote_connection_id", "observed_revision"),
        ("binding_id", "remote_connection_id", "content_sha256"),
    ],
    "source_accounts": [
        ("binding_id", "remote_account_id", "observed_revision"),
        ("binding_id", "remote_account_id", "content_sha256"),
    ],
    "source_account_aliases": [
        (
            "binding_id",
            "remote_account_id",
            "alias_kind",
            "related_binding_id",
            "related_remote_account_id",
        )
    ],
    "source_instruments": [
        ("provider", "remote_instrument_id", "observed_revision"),
        ("provider", "remote_instrument_id", "content_sha256"),
    ],
    "source_balance_snapshots": [("batch_id", "component", "currency")],
    "source_position_snapshots": [
        ("batch_id", "remote_instrument_id", "position_discriminator")
    ],
    "source_tax_lot_snapshots": [
        ("batch_id", "remote_instrument_id", "position_discriminator", "lot_key")
    ],
    "source_transactions": [
        ("binding_id", "remote_account_id", "identity_key", "observed_revision"),
        ("binding_id", "remote_account_id", "identity_key", "content_sha256"),
    ],
    "source_order_observations": [
        ("binding_id", "remote_account_id", "remote_order_id", "observed_revision"),
        ("binding_id", "remote_account_id", "remote_order_id", "content_sha256"),
    ],
    "source_payloads": [("content_hmac",)],
    "source_payload_observations": [("sync_run_id", "payload_id", "page_locator")],
    "source_fetch_coverage": [
        (
            "binding_id",
            "remote_account_id",
            "resource",
            "sync_run_id",
            "window_start",
            "window_end",
        )
    ],
    "source_capabilities": [
        ("binding_id", "remote_account_id", "resource", "observed_revision")
    ],
}

TYPED_CHILDREN = {
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
}
OBSERVED = {
    "source_connections",
    "source_accounts",
    "source_instruments",
    "source_transactions",
    "source_order_observations",
    "source_capabilities",
}


def _tables() -> dict[str, str]:
    return {s.table: s.sql for s in mm.statements() if s.kind == "table"}


def _triggers() -> dict[str, str]:
    return {s.name: s.sql for s in mm.statements() if s.kind == "trigger"}


def _columns(ddl: str) -> dict[str, str]:
    """Column name -> definition (the lines before the first key/constraint)."""
    cols: dict[str, str] = {}
    for raw in ddl.splitlines()[1:]:
        line = raw.strip().rstrip(",")
        if line.startswith(")"):
            break
        word = line.split()[0]
        if word.upper() in {"PRIMARY", "UNIQUE", "INDEX", "KEY", "CONSTRAINT"}:
            continue
        cols[word] = line
    return cols


def _unique_keys(ddl: str) -> list[tuple[str, ...]]:
    return [
        tuple(c.strip() for c in m.group(1).split(","))
        for m in re.finditer(r"UNIQUE KEY \w+ \(([^)]*)\)", ddl)
    ]


# ---- structure ------------------------------------------------------------


def test_every_mirror_table_is_created_if_not_exists():
    tables = _tables()
    assert set(tables) >= EXPECTED_TABLES
    assert set(tables) - EXPECTED_TABLES == {"schema_migrations"}
    for name, ddl in tables.items():
        assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {name} (")
        assert "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" in ddl


@pytest.mark.parametrize(("table", "column"), sorted(DECIMALS))
def test_decimal_precision_is_exact(table, column):
    col = _columns(_tables()[table])[column]
    assert f" {DECIMALS[(table, column)]} NULL" in col
    # paired state column (FR-008): value / null / absent / unsupported
    state = _columns(_tables()[table])[f"{column}_state"]
    assert "ENUM('value','null','absent','unsupported') NOT NULL" in state


def test_no_float_or_unlisted_decimal_anywhere():
    allowed = set(DECIMALS.values())
    for name, ddl in _tables().items():
        assert not re.search(r"\b(FLOAT|DOUBLE|REAL)\b", ddl), name
        for dec in re.findall(r"DECIMAL\(\d+,\d+\)", ddl):
            assert dec in allowed, (name, dec)


@pytest.mark.parametrize("table", sorted(UNIQUES))
def test_unique_keys_exact(table):
    assert _unique_keys(_tables()[table]) == UNIQUES[table]


def test_no_unique_key_contains_a_quantity_or_price():
    banned = {"units", "price", "amount", "quantity", "cost_basis", "fee"}
    for name, ddl in _tables().items():
        for key in _unique_keys(ddl):
            assert not banned & set(key), (name, key)


def test_value_state_check_constraints_present():
    ddl = _tables()["source_position_snapshots"]
    assert "CHECK ((units_state = 'value') = (units IS NOT NULL))" in ddl


def test_ids_and_provider_ids_types():
    cols = _columns(_tables()["source_snapshot_batches"])
    assert "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin" in cols["id"]
    assert (
        "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
        in cols["remote_account_id"]
    )
    assert (
        "CHAR(3) CHARACTER SET ascii NOT NULL"
        in _columns(_tables()["source_balance_snapshots"])["currency"]
    )
    assert "DEFAULT" not in _columns(_tables()["source_balance_snapshots"])["currency"]


def test_batch_generation_columns_and_zero_row_rule():
    ddl = _tables()["source_snapshot_batches"]
    cols = _columns(ddl)
    assert (
        "ENUM('open','incomplete','complete','complete_empty','quarantined') NOT NULL"
        in cols["completion_state"]
    )
    for c in ("committed_at", "payload_set_hmac", "content_sha256"):
        assert c in cols and "NOT NULL" not in cols[c]
    assert "CHECK (completion_state <> 'complete_empty' OR row_count = 0)" in ddl
    assert "CHECK (completion_state <> 'complete' OR row_count > 0)" in ddl
    assert "ENUM('accounts','connections','balances_v2'" in cols["resource"]


def test_coverage_window_sentinels_keep_unique_key_effective():
    cols = _columns(_tables()["source_fetch_coverage"])
    for c in ("window_start", "window_end"):
        assert "NOT NULL DEFAULT '1000-01-01'" in cols[c]


def test_payloads_content_addressed_blob():
    cols = _columns(_tables()["source_payloads"])
    assert "LONGBLOB NOT NULL" in cols["ciphertext"]
    assert "CHAR(64)" in cols["content_hmac"]
    assert "erased_at" in cols


# ---- triggers (append-only / immutability) -------------------------------


def test_batch_freeze_triggers():
    trg = _triggers()
    upd = trg["trg_source_snapshot_batches_bu"]
    assert "BEFORE UPDATE ON source_snapshot_batches" in upd
    assert "OLD.committed_at IS NOT NULL" in upd
    assert "SIGNAL SQLSTATE '45000'" in upd
    assert "NEW.content_sha256 IS NULL" in upd  # commit requires the rebuild hash
    assert "complete_empty" in upd
    bd = trg["trg_source_snapshot_batches_bd"]
    assert "BEFORE DELETE" in bd and "SIGNAL" in bd


@pytest.mark.parametrize("table", sorted(TYPED_CHILDREN))
def test_typed_children_blocked_once_batch_committed(table):
    trg = _triggers()
    for event in ("INSERT", "UPDATE", "DELETE"):
        sql = trg[f"trg_{table}_b{event[0].lower()}"]
        assert f"BEFORE {event} ON {table}" in sql
        assert "source_snapshot_batches" in sql
        assert "committed_at IS NOT NULL" in sql
        assert "SIGNAL SQLSTATE '45000'" in sql


@pytest.mark.parametrize("table", sorted(OBSERVED))
def test_observed_revision_tables_only_move_last_observed(table):
    trg = _triggers()
    upd = trg[f"trg_{table}_bu"]
    assert "NOT (" in upd and "<=>" in upd and "SIGNAL" in upd
    assert "last_observed_at" not in upd
    # immutable evidence columns are compared; the moving column is not
    assert "OLD.content_sha256 <=> NEW.content_sha256" in upd
    assert "OLD.observed_revision <=> NEW.observed_revision" in upd
    assert "BEFORE DELETE ON" in trg[f"trg_{table}_bd"]


def test_accounts_may_also_set_removed_at():
    upd = _triggers()["trg_source_accounts_bu"]
    assert "OLD.removed_at" not in upd


@pytest.mark.parametrize(
    "table",
    ["source_account_aliases", "source_payload_observations", "source_payloads"],
)
def test_other_evidence_tables_guarded(table):
    trg = _triggers()
    assert f"trg_{table}_bu" in trg and f"trg_{table}_bd" in trg


def test_payload_update_only_for_erasure():
    upd = _triggers()["trg_source_payloads_bu"]
    assert "OLD.content_hmac <=> NEW.content_hmac" in upd
    assert "OLD.ciphertext" in upd and "erased_at" in upd
    assert "OLD.media_type <=> NEW.media_type" in upd
    assert "NEW.erased_at IS NULL" in upd  # ciphertext may only change when erasing


def test_batch_cannot_be_inserted_already_committed():
    bi = _triggers()["trg_source_snapshot_batches_bi"]
    assert "BEFORE INSERT ON source_snapshot_batches" in bi
    assert "NEW.committed_at IS NOT NULL" in bi and "SIGNAL" in bi


def test_payload_observation_insert_blocked_for_committed_batch():
    bi = _triggers()["trg_source_payload_observations_bi"]
    assert "BEFORE INSERT ON source_payload_observations" in bi
    assert "b.id = NEW.batch_id" in bi and "b.committed_at IS NOT NULL" in bi
    assert "SIGNAL" in bi


def test_payload_erasure_requires_empty_ciphertext_and_is_final():
    upd = _triggers()["trg_source_payloads_bu"]
    assert "NEW.erased_at IS NOT NULL AND LENGTH(NEW.ciphertext) <> 0" in upd
    assert "OR OLD.erased_at IS NOT NULL THEN" in upd  # any update of a tombstone


def test_sync_writer_has_no_schema_wide_or_schema_migrations_grant():
    grants = mm.grant_statements()
    writer = [g for g in grants if "'pdp_sync_writer'" in g and g.startswith("GRANT")]
    assert not any(".* TO 'pdp_sync_writer'" in g for g in writer)
    assert not any("schema_migrations" in g for g in writer)
    for t in EXPECTED_TABLES:
        assert (
            f"GRANT SELECT, INSERT ON openbb_snaptrade_cache.{t} TO 'pdp_sync_writer';"
            in grants
        )
    assert any(
        "schema_migrations" in g and "'pdp_migrator'" in g and "INSERT" in g
        for g in grants
    )


def test_mutable_state_tables_have_no_blanket_freeze():
    trg = _triggers()
    for table in ("source_sync_runs", "source_fetch_coverage"):
        assert f"trg_{table}_bd" in trg  # nothing is ever deleted
        assert f"trg_{table}_bu" not in trg


def test_every_trigger_is_unique_and_short():
    names = [s.name for s in mm.statements() if s.kind == "trigger"]
    assert len(names) == len(set(names))
    assert all(len(n) <= 64 for n in names)


# ---- targets ---------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "openbb_fmp_cache_test",
        "OPENBB_FMP_CACHE_TEST",
        "openbb_fmp_cache",
        "openbb_portfolio",
        "mysql",
        "",
        "openbb_snaptrade_cache; DROP DATABASE x",
        "openbb_snaptrade_cache2",
    ],
)
def test_refuses_any_other_target(name, capsys):
    rc = mm.run(["--database", name, "--apply", "--yes"], connect=_boom)
    assert rc == 2
    assert "refus" in capsys.readouterr().err.lower()


def test_fmp_live_schema_has_explicit_message(capsys):
    assert mm.run(["--database", "openbb_fmp_cache_test"], connect=_boom) == 2
    assert "openbb_fmp_cache_test" in capsys.readouterr().err


def test_resolve_target_default():
    assert mm.resolve_target(None) == TARGET
    assert mm.resolve_target(TARGET) == TARGET


def _boom(*_a, **_k):
    raise AssertionError("must not connect")


def test_dry_run_prints_ddl_and_target_and_never_connects(capsys):
    assert mm.run([], connect=_boom) == 0
    out = capsys.readouterr().out
    assert f"target database: {TARGET}" in out
    assert "dry run" in out.lower()
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in out
    assert "CREATE TRIGGER trg_source_snapshot_batches_bu" in out
    assert "DELIMITER" in out


def test_apply_requires_explicit_flag_and_settings(monkeypatch, capsys):
    for name in list(__import__("os").environ):
        if name.startswith("PDP_MIRROR_DB_"):
            monkeypatch.delenv(name)
    # --apply without own settings: error, never falls back to DB_NAME/MYSQL_*
    assert mm.run(["--apply", "--yes"], connect=None) == 2
    assert "PDP_MIRROR_DB_" in capsys.readouterr().err


def test_env_database_name_must_match_target(monkeypatch, capsys):
    for k, v in {
        "PDP_MIRROR_DB_HOST": "127.0.0.1",
        "PDP_MIRROR_DB_PORT": "1",
        "PDP_MIRROR_DB_USER": "u",
        "PDP_MIRROR_DB_PASSWORD": "p",
        "PDP_MIRROR_DB_NAME": "openbb_fmp_cache_test",
    }.items():
        monkeypatch.setenv(k, v)
    assert mm.run(["--apply", "--yes"], connect=_boom) == 2
    assert "refus" in capsys.readouterr().err.lower()


# ---- apply via fake cursor -------------------------------------------------


class FakeCursor:
    """Tiny in-memory stand-in for the migration's SQL dialect."""

    def __init__(self, state, database=TARGET):
        self.state = state
        self.database = database
        self.log: list[str] = []
        self._row = None

    def execute(self, sql, params=None):
        self.log.append(sql)
        s = " ".join(sql.split())
        self._row = None
        if s == "SELECT DATABASE()":
            self._row = (self.database,)
        elif s.startswith("CREATE TABLE IF NOT EXISTS"):
            self.state["tables"].add(s.split()[5])
        elif s.startswith("CREATE TRIGGER"):
            name = s.split()[2]
            assert name not in self.state["triggers"], "duplicate trigger create"
            self.state["triggers"].add(name)
        elif s.startswith("SELECT CURRENT_USER"):
            self._row = ("migrator@%", "STRICT_TRANS_TABLES")
        elif s.startswith("SELECT ACTION_STATEMENT"):
            # what information_schema.TRIGGERS holds for a created trigger (#1727)
            st = next(x for x in mm.statements() if x.name == params[0])
            parts = st.sql.split()
            self._row = (
                st.sql[st.sql.index("BEGIN") :],
                parts[3],
                parts[4],
                parts[6],
                "migrator@%",
                "STRICT_TRANS_TABLES",
            )
        elif "FROM information_schema.TRIGGERS" in s:
            self._row = (1,) if params[0] in self.state["triggers"] else None
        elif s.startswith("SELECT 1 FROM schema_migrations"):
            self._row = (1,) if params[0] in self.state["versions"] else None
        elif s.startswith("INSERT INTO schema_migrations"):
            self.state["versions"].add(params[0])
        elif s.startswith("SET SESSION") or s.startswith("SET STATEMENT"):
            raise AssertionError("no session state / SET STATEMENT expected")

    def fetchone(self):
        return self._row

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


@pytest.fixture
def mirror_env(monkeypatch):
    for k, v in {
        "PDP_MIRROR_DB_HOST": "127.0.0.1",
        "PDP_MIRROR_DB_PORT": "1",
        "PDP_MIRROR_DB_USER": "migrator",
        "PDP_MIRROR_DB_PASSWORD": "x",
        "PDP_MIRROR_DB_NAME": TARGET,
    }.items():
        monkeypatch.setenv(k, v)


def _fresh_state():
    return {"tables": set(), "triggers": set(), "versions": set()}


def test_apply_creates_everything_then_rerun_is_noop(mirror_env, capsys):
    state = _fresh_state()
    cur = FakeCursor(state)
    conn = FakeConn(cur)
    assert mm.run(["--apply", "--yes"], connect=lambda _db: conn) == 0
    assert state["tables"] >= EXPECTED_TABLES
    assert state["versions"] == {mm.MIGRATION_VERSION}
    assert {s.name for s in mm.statements() if s.kind == "trigger"} == state["triggers"]
    assert cur.log[0] == "SELECT DATABASE()"
    assert conn.closed

    cur2 = FakeCursor(state)
    assert mm.run(["--apply", "--yes"], connect=lambda _db: FakeConn(cur2)) == 0
    writes = [q for q in cur2.log if q.lstrip().startswith(("CREATE", "INSERT"))]
    assert not [q for q in writes if "schema_migrations" not in q]
    assert "up to date" in capsys.readouterr().out.lower()


def test_partial_state_resumes_without_duplicate_triggers(mirror_env):
    state = _fresh_state()
    first = next(s.name for s in mm.statements() if s.kind == "trigger")
    state["triggers"].add(first)
    cur = FakeCursor(state)
    assert mm.run(["--apply", "--yes"], connect=lambda _db: FakeConn(cur)) == 0
    assert not any(q.startswith(f"CREATE TRIGGER {first} ") for q in cur.log)


def test_apply_refuses_when_connection_lands_in_other_database(mirror_env, capsys):
    cur = FakeCursor(_fresh_state(), database="openbb_fmp_cache_test")
    assert mm.run(["--apply", "--yes"], connect=lambda _db: FakeConn(cur)) == 2
    assert not [q for q in cur.log if q.lstrip().startswith("CREATE")]
    assert "refus" in capsys.readouterr().err.lower()


def test_apply_without_yes_needs_matching_confirmation(mirror_env, monkeypatch):
    cur = FakeCursor(_fresh_state())
    monkeypatch.setattr("builtins.input", lambda _p: "wrong")
    assert mm.run(["--apply"], connect=lambda _db: FakeConn(cur)) == 2
    assert not cur.log


def test_errors_never_echo_credentials(mirror_env, capsys):
    def failing(_db):
        raise RuntimeError("cannot connect with password x")

    assert mm.run(["--apply", "--yes"], connect=failing) == 1
    captured = capsys.readouterr()
    assert "password" not in (captured.out + captured.err).lower()


# ---- grants (text only) ----------------------------------------------------


def test_emit_grants_is_text_only_and_least_privilege(capsys):
    assert mm.run(["--emit-grants"], connect=_boom) == 0
    out = capsys.readouterr().out
    assert "ON openbb_snaptrade_cache.* TO 'pdp_sync_writer'" not in out
    assert (
        "GRANT SELECT, INSERT ON openbb_snaptrade_cache.source_accounts "
        "TO 'pdp_sync_writer'" in out
    )
    assert (
        "GRANT SELECT ON openbb_snaptrade_cache.source_payloads TO 'pdp_payload_reader'"
        in out
    )
    assert not re.search(r"\bDELETE\b", out.replace("-- ", ""))
    assert "GRANT OPTION" not in out
    assert "*.*" not in out
    assert "openbb_fmp_cache" not in out
    assert "pdp_publisher" in out and "pdp_mirror_reader" in out
    # publisher and mirror reader never see raw payloads
    for line in out.splitlines():
        if "source_payloads" in line and line.startswith("GRANT"):
            assert "pdp_payload_reader" in line or "pdp_sync_writer" in line
    assert "'pdp_reader'" not in out  # canonical-only role: no mirror grant


def test_grant_lines_only_reference_the_mirror_schema(capsys):
    mm.run(["--emit-grants"], connect=_boom)
    for line in capsys.readouterr().out.splitlines():
        if line.startswith("GRANT"):
            assert re.search(r"ON openbb_snaptrade_cache\.", line), line


# ---- import boundary -------------------------------------------------------


def test_module_never_imports_fmp_cached():
    pkg = Path(mm.__file__).parent
    for path in pkg.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            for m in mods:
                assert "fmp_cached" not in m, (path, m)
                assert "db_target" not in m, (path, m)


# ---- migrator grants for the trigger definer -------------------------------

# Columns whose values are money, quantities or raw evidence: never granted to
# the migrator.
_SENSITIVE = re.compile(
    r"amount|price|units|quantity|fee|fx_rate|cost|balance|ciphertext|"
    r"content_hmac|request_params|description|symbol|cusip|isin|figi|label"
)


def _insert_path_refs() -> dict[str, set[str]]:
    """Columns read by triggers that fire on the INSERT / commit path."""
    tables = {t.name: t for t in mm.TABLES}
    refs: dict[str, set[str]] = {}
    for st in mm.statements():
        if st.kind != "trigger":
            continue
        guard = tables[st.table].guard
        if guard in ("observed", "payload") and st.table != (
            "source_payload_observations"
        ):
            continue  # UPDATE-only evidence compare (documented, see privileges.md)
        own = set(re.findall(r"(?:OLD|NEW)\.(\w+)", st.sql))
        if own:
            refs.setdefault(st.table, set()).update(own)
        batch = set(re.findall(r"\bb\.(\w+)", st.sql))
        if batch:
            refs.setdefault("source_snapshot_batches", set()).update(batch)
    return refs


def test_migrator_selects_exactly_the_insert_path_trigger_columns():
    """The trigger definer gets SELECT on what the insert path reads, no more."""
    granted = {t: set(c) for t, c in mm.MIGRATOR_TRIGGER_COLUMNS.items()}
    assert granted == _insert_path_refs()
    for cols in granted.values():
        for col in cols:
            assert not _SENSITIVE.search(col), col


def test_emit_grants_phases(capsys):
    """Phase 1 runs before --apply, phase 2 (per-table) after it."""
    assert mm.run(["--emit-grants=roles"], connect=_boom) == 0
    roles = capsys.readouterr().out
    assert "CREATE ROLE IF NOT EXISTS" in roles
    assert "CREATE TABLE IF NOT EXISTS openbb_snaptrade_cache.schema_migrations" in (
        roles
    )
    assert "TO 'pdp_sync_writer'" not in roles  # per-table grants need the tables
    assert mm.run(["--emit-grants=tables"], connect=_boom) == 0
    tables = capsys.readouterr().out
    assert "CREATE ROLE" not in tables and "schema_migrations" not in tables
    assert (
        "GRANT SELECT (batch_id) ON openbb_snaptrade_cache.source_position_snapshots"
        " TO 'pdp_migrator';" in tables
    )
    assert mm.run(["--emit-grants"], connect=_boom) == 0
    both = capsys.readouterr().out
    assert both.index("-- phase 1/2") < both.index("CREATE ROLE")
    assert both.index("-- phase 2/2") < both.index("TO 'pdp_sync_writer'")

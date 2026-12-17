"""FS-039 (#1580) erasure DDL and grant text: least privilege, dry run by default.

Static checks over the rendered text plus a fake connection for the mirror
``_apply`` order. The live behaviour is in ``test_erasure_live.py``.
"""

# ruff: noqa: D103, S608

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    migrate_erasure as me,
    migrate_publication as mp,
)
from portfolio_utils.snaptrade_cache import (
    migrate_mirror_erasure as mme,
    migrate_source_mirror as base,
)

PORTFOLIO_GRANTS = me.grants_sql().splitlines()
MIRROR_GRANTS = mme.grant_statements()
ALL_GRANTS = [g for g in PORTFOLIO_GRANTS + MIRROR_GRANTS if g.startswith("GRANT")]


def _boom(_db):
    raise AssertionError("dry run must never connect")


# -- least privilege -----------------------------------------------------------


def test_delete_is_granted_only_to_the_dedicated_eraser_role():
    deletes = [g for g in ALL_GRANTS if re.search(r"\bDELETE\b", g)]
    assert deletes, "the eraser needs DELETE somewhere"
    for grant in deletes:
        assert grant.endswith("TO 'pdp_eraser';"), grant


def test_no_grant_option_wildcard_or_schema_wide_grant():
    for grant in ALL_GRANTS:
        assert "GRANT OPTION" not in grant.upper(), grant
        assert "ALL PRIVILEGES" not in grant.upper(), grant
        assert "*.*" not in grant and ".* " not in grant, grant
        assert re.search(r" ON [a-z_]+\.[a-z_]+ ", grant), grant


def test_eraser_selects_keys_only_never_values():
    """Every SELECT the eraser holds on a data table is column-scoped."""
    for grant in ALL_GRANTS:
        if "pdp_eraser" not in grant or "SELECT" not in grant:
            continue
        if f".{me.TOMBSTONES} " in grant or f".{mme.ERASURES} " in grant:
            continue  # its own bookkeeping tables (no financial values)
        assert re.search(r"SELECT \([a-z_, ]+\)", grant), grant
        cols = re.search(r"SELECT \(([a-z_, ]+)\)", grant).group(1)
        for value_col in ("ciphertext", "quantity", "amount", "market_value"):
            assert value_col not in cols, grant


def test_portfolio_delete_tables_never_include_csv_originals():
    """Accounts, receipts, mappings and tombstones are never deletable."""
    kept = {
        "accounts",
        "ingest_receipts",
        "account_source_links",
        me.TOMBSTONES,
        "connector_bindings",
    }
    assert kept.isdisjoint(me.ERASER_DELETE_TABLES)


def test_fences_read_tombstones_by_column():
    for role in me.READ_ROLES:
        assert any(
            f"ON {me.DB}.{me.TOMBSTONES} TO '{role}'" in g
            and g.startswith("GRANT SELECT (")
            for g in PORTFOLIO_GRANTS
        ), role


# -- portfolio migration ------------------------------------------------------


def test_portfolio_migration_requires_publication_and_is_versioned():
    assert me.MIGRATION.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)
    assert (me.MIGRATION.name, me.MIGRATION.version) == ("portfolio_erasure", "1")


def test_tombstones_refuse_update_and_delete():
    sql = "\n".join(t.ddl for t in me.TRIGGERS)
    assert f"BEFORE UPDATE ON {me.TOMBSTONES}" in sql
    assert f"BEFORE DELETE ON {me.TOMBSTONES}" in sql
    assert sql.count("SIGNAL SQLSTATE") >= 2


def test_every_deletable_table_has_a_snaptrade_only_delete_guard():
    """#1580 review: the grant cannot restrict rows; a trigger on each does."""
    guards = {t.name: t.ddl for t in me.TRIGGERS if t.name.endswith("_erase_bd")}
    assert set(guards) == {f"trg_{t}_erase_bd" for t in me.ERASER_DELETE_TABLES}
    for name, ddl in guards.items():
        assert "BEFORE DELETE" in ddl and "SIGNAL SQLSTATE" in ddl, name
        assert "'snaptrade'" in ddl, name
        assert "IF NOT (" in ddl, name


def test_guard_definer_reads_are_granted_to_the_migrator():
    text = me.table_grants_sql()
    for table, cols in me.MIGRATOR_GUARD_COLUMNS.items():
        assert (
            f"GRANT SELECT ({', '.join(cols)}) ON {me.DB}.{table} TO 'pdp_migrator';"
            in text
        )
    # every OLD.<column> a guard reads is granted on its own table
    for table, cond in me.DELETE_GUARDS.items():
        for col in re.findall(r"OLD\.([a-z_]+)", cond):
            assert col in me.MIGRATOR_GUARD_COLUMNS[table], (table, col)


def test_portfolio_dry_run_never_connects(capsys):
    assert me.run([], connect=_boom) == 0
    out = capsys.readouterr().out
    assert f"CREATE TABLE IF NOT EXISTS {me.TOMBSTONES}" in out
    assert "dry run" in out.lower()


# -- mirror migration ---------------------------------------------------------


def test_mirror_replaces_every_original_delete_blocker_but_payloads():
    originals = {
        s.name
        for s in base.statements()
        if s.kind == "trigger" and "BEFORE DELETE" in s.sql
    }
    replaced = {s.name for s in mme.delete_triggers()}
    assert replaced <= originals
    left = {n for n in originals - replaced}
    assert left == {"trg_source_payloads_bd", "trg_source_instruments_bd"}


def test_mirror_delete_triggers_allow_only_erased_bindings():
    for st in mme.delete_triggers():
        assert "SIGNAL SQLSTATE" in st.sql, st.name
        assert re.search(rf"(FROM|JOIN) {mme.ERASURES} e\b", st.sql), st.name
        assert "NOT EXISTS" in st.sql, st.name


def test_mirror_insert_guards_cover_every_binding_table():
    guarded = {st.table for st in mme.insert_guards()}
    assert guarded == set(mme.BINDING_TABLES)
    for st in mme.insert_guards():
        assert "NEW.binding_id" in st.sql and "SIGNAL SQLSTATE" in st.sql


def test_mirror_dry_run_never_connects(capsys):
    assert mme.run([], connect=_boom) == 0
    out = capsys.readouterr().out
    assert "dry run" in out.lower()
    assert f"CREATE TABLE IF NOT EXISTS {mme.ERASURES}" in out
    assert out.count("DROP TRIGGER IF EXISTS") == len(mme.delete_triggers())


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.row = None

    def execute(self, sql, params=None):
        self.conn.log.append(sql)
        s = sql.strip().upper()
        if s.startswith("SELECT DATABASE"):
            self.row = (self.conn.db,)
        elif "SCHEMA_MIGRATIONS" in s and s.startswith("SELECT"):
            self.row = (1,) if params[0] in self.conn.applied else None
        elif "INFORMATION_SCHEMA.TRIGGERS" in s:
            self.row = None
        else:
            self.row = None

    def fetchone(self):
        return self.row


class _Conn:
    def __init__(self, applied):
        self.db, self.applied, self.log, self.commits = "mirror_db", applied, [], 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def test_mirror_apply_refuses_without_source_mirror():
    conn = _Conn(applied=set())
    assert mme._apply(conn, "mirror_db") == 2
    assert not any(s.startswith(("CREATE", "DROP")) for s in conn.log)


def test_mirror_apply_creates_ledger_before_replacing_triggers():
    conn = _Conn(applied={mme.REQUIRES})
    assert mme._apply(conn, "mirror_db") == 0
    first_drop = next(i for i, s in enumerate(conn.log) if s.startswith("DROP"))
    create_table = next(
        i for i, s in enumerate(conn.log) if s.startswith("CREATE TABLE")
    )
    assert create_table < first_drop
    assert conn.log[-1].startswith("INSERT INTO schema_migrations")
    assert conn.commits == 1


@pytest.mark.parametrize("db", ["mirror_db"])
def test_mirror_apply_refuses_another_database(db):
    conn = _Conn(applied={mme.REQUIRES})
    conn.db = "other"
    assert mme._apply(conn, db) == 2

"""Opt-in live test: legacy import + compat views on a THROWAWAY MySQL (#1553).

Skipped unless ``PDP_DDL_SMOKE_DSN`` is set (same contract, loopback only, never
port 3306, as ``test_ddl_live_smoke``). Uses synthetic legacy rows in a scratch
schema; nothing real is read or written.
"""

# pylint: disable=redefined-outer-name,too-many-locals,unused-import
# ruff: noqa: S101, S608, D103, F401, F811

from __future__ import annotations

import dataclasses
import re
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from portfolio_utils.import_wizard import migrate_fidelity_history as hist
from portfolio_utils.parse_fidelity_positions import CREATE_TABLE_SQL
from portfolio_utils.portfolio_db import (
    _migrate,
    legacy_import as li,
    migrate_compat_views as mv,
    migrate_core,
)

from .test_ddl_live_smoke import (  # noqa: F401  (fixtures)
    Schemas,
    Smoke,
    _connect,
    _count,
    _exec,
    _offline,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration
D = Decimal
SNAP = datetime(2026, 1, 5, 10, 0, 0)
PROV = ("a" * 64, 1, "r" * 64, "test", "1")
LEGACY_TABLES = ("equity_grants", "equity_vests", "account_activity")


@pytest.fixture
def legacy(applied: Schemas):
    """Scratch legacy schema with synthetic rows, plus its admin connection."""
    name = f"pdp_smoke_l_{applied.tag}"
    admin = applied.admin()
    _exec(admin, f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
    conn = _connect(applied.cfg, name)
    _exec(conn, CREATE_TABLE_SQL)
    for ddl in hist.DDL.values():
        _exec(conn, ddl)
    from portfolio_utils.import_wizard import migrate_bank_transactions as bank

    _exec(conn, bank.BANK_TRANSACTIONS_DDL)
    seed(conn)
    try:
        yield name, conn
    finally:
        _exec(admin, f"DROP DATABASE IF EXISTS `{name}`")
        conn.close()
        admin.close()


def seed(conn) -> None:
    label = "Individual - TOD (X12345678)"
    for i, (sym, qty) in enumerate((("AAA", "10.5000"), ("AAA", "10.5000"))):
        _exec(
            conn,
            "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol,"
            " description, acquired, term, current_value, quantity, avg_cost_basis,"
            " cost_basis_total) VALUES (%s,%s,%s,'Alpha',%s,'Long',%s,%s,%s,%s)",
            (
                SNAP,
                label,
                sym,
                date(2024, 3, 1),
                "1000.1234",
                qty,
                "90.1234",
                "946.2957",
            ),
        )
    _exec(
        conn,
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol,"
        " quantity) VALUES (%s,%s,'BBB',0)",
        (SNAP, label),
    )
    prov = (
        "source_file_sha256, source_line, import_receipt_id, importer, importer_version"
    )
    _exec(
        conn,
        "INSERT INTO account_activity (institution, account_name, account_type,"
        " trade_date, action, action_text, symbol, quantity, price, amount, currency,"
        f" fingerprint, {prov}) VALUES ('fidelity',%s,'taxable',%s,'buy','YOU BOUGHT','AAA',"
        "%s,%s,%s,'USD',%s,%s,%s,%s,%s,%s)",
        (label, date(2025, 5, 5), "1.000001", "10.123456", "-10.12", "f" * 64, *PROV),
    )
    _exec(
        conn,
        "INSERT INTO open_lots (institution, snapshot_date, account_name, account_type,"
        " symbol, date_acquired, quantity, current_value, term, fingerprint,"
        f" {prov}) VALUES ('fidelity',%s,%s,'taxable','AAA',%s,%s,%s,'LT',%s,%s,%s,%s,%s,%s)",
        (date(2026, 1, 5), label, date(2020, 1, 2), "2.5", "5.00", "b" * 64, *PROV),
    )
    _exec(
        conn,
        "INSERT INTO realized_lots (institution, account_name, account_type, symbol,"
        " cusip, quantity, date_sold, proceeds, term, fingerprint,"
        f" {prov}) VALUES ('fidelity',%s,'taxable','AAA','037833100',%s,%s,%s,'ST',%s,%s,%s,%s,%s,%s)",
        (label, "3", date(2025, 6, 1), "30.00", "c" * 64, *PROV),
    )
    _exec(
        conn,
        "INSERT INTO equity_grants (institution, account_name, plan_type, symbol,"
        f" fingerprint, {prov}) VALUES ('fidelity',%s,'RSU','AAA',%s,%s,%s,%s,%s,%s)",
        (label, "d" * 64, *PROV),
    )
    conn.commit()


def table_checksum(conn, schema: str) -> dict[str, tuple]:
    out = {}
    for table in li.LEGACY_TABLES:
        cur = _exec(conn, f"CHECKSUM TABLE `{schema}`.`{table}`")
        out[table] = cur.fetchone()
    return out


def run(applied: Schemas, legacy_name: str, legacy_conn_, owner: str) -> li.Report:
    del legacy_conn_  # the importer gets its own session; it turns READ ONLY on
    writer = _connect(applied.cfg, applied.core_db)
    writer.autocommit(False)
    reader_conn = _connect(applied.cfg, legacy_name)
    try:
        return li.run_import(
            li.LegacyReader(reader_conn, legacy_name), writer, owner_label=owner
        )
    finally:
        writer.close()
        reader_conn.close()


def counts(applied: Schemas, table: str) -> int:
    conn = applied.admin(applied.core_db)
    try:
        return _count(conn, f"SELECT COUNT(*) FROM {table}")
    finally:
        conn.close()


def test_import_is_exact_idempotent_and_leaves_legacy_untouched(
    applied: Schemas, legacy
) -> None:
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    owner_id = str(uuid.uuid4())
    _exec(
        admin,
        "INSERT INTO owners (id, owner_id, label) VALUES (%s,%s,'synthetic')",
        (owner_id, owner_id),
    )
    before = table_checksum(lconn, legacy_name)

    first = run(applied, legacy_name, lconn, "synthetic")
    assert first.written["Portfolio_Positions"]["inserted"] == 3
    assert first.written["account_activity"]["inserted"] == 1
    assert first.written["open_lots"]["inserted"] == 1
    assert first.written["realized_lots"]["inserted"] == 1
    snapshot = {
        t: counts(applied, t)
        for t in (
            "accounts",
            "instruments",
            "account_snapshots",
            "position_snapshots",
            "activities",
            "activity_revisions",
            "open_lot_snapshots",
            "realized_lots",
            "lot_source_links",
            "legacy_import_runs",
            "ingest_receipts",
        )
    }
    assert snapshot["accounts"] == 1 and snapshot["instruments"] == 2
    assert snapshot["position_snapshots"] == 3 and snapshot["legacy_import_runs"] == 4

    # exactness, VSTATE and XXX
    row = _exec(
        admin,
        "SELECT price, price_state, units, units_state, cost_basis_total, currency,"
        " row_kind, position_discriminator FROM position_snapshots"
        " ORDER BY position_discriminator, id LIMIT 1",
    ).fetchone()
    assert row[0] is None and row[1] == "absent" and row[3] == "value"
    assert row[4] == D("946.29570000") and row[5] == "XXX"
    act = _exec(
        admin,
        "SELECT price, price_state, commission_state, currency, amount FROM"
        " activity_revisions",
    ).fetchone()
    assert act[0] == D("10.1234560000") and act[1] == "value"
    assert act[2] == "absent" and act[3] == "USD" and act[4] == D("-10.12000000")
    zero = _exec(
        admin,
        "SELECT units, units_state FROM position_snapshots ps JOIN instruments i"
        " ON i.id = ps.instrument_id WHERE i.primary_symbol = 'BBB'",
    ).fetchone()
    assert zero[0] == 0 and zero[1] == "value"  # a zero stays a real zero
    labels = [
        r[0] for r in _exec(admin, "SELECT masked_label FROM accounts").fetchall()
    ]
    assert all(len(re.findall(r"\d", x)) <= 4 for x in labels)
    assert not any("12345678" in x for x in labels)
    cusip = _exec(admin, "SELECT cusip FROM instruments WHERE primary_symbol='AAA'")
    assert cusip.fetchone()[0] == "037833100"
    status = {r[0] for r in _exec(admin, "SELECT DISTINCT status FROM activities")}
    assert status == {"staged"}

    # re-run inserts nothing
    second = run(applied, legacy_name, lconn, "synthetic")
    assert all(v == {"skipped_unchanged": 1} for v in second.written.values())
    assert {t: counts(applied, t) for t in snapshot} == snapshot

    lot_links = counts(applied, "lot_source_links")
    # legacy grows: only the new fact is inserted
    _exec(
        lconn,
        "INSERT INTO account_activity (institution, account_name, account_type,"
        " trade_date, action, action_text, symbol, amount, fingerprint,"
        " source_file_sha256, source_line, import_receipt_id, importer,"
        " importer_version) VALUES ('fidelity','Individual - TOD (X12345678)',"
        "'taxable','2025-05-06','dividend','DIVIDEND','AAA','1.00',%s,%s,%s,%s,%s,%s)",
        ("9" * 64, *PROV),
    )
    lconn.commit()
    _exec(
        lconn,
        "INSERT INTO open_lots (institution, snapshot_date, account_name, account_type,"
        " symbol, date_acquired, quantity, term, fingerprint, source_file_sha256,"
        " source_line, import_receipt_id, importer, importer_version) VALUES"
        " ('fidelity','2026-01-05','Individual - TOD (X12345678)','taxable','AAA',"
        "'2021-02-03','1',' ',%s,%s,%s,%s,%s,%s)",
        ("8" * 64, *PROV),
    )
    lconn.commit()
    third = run(applied, legacy_name, lconn, "synthetic")
    assert third.written["open_lots"]["inserted"] == 2  # grown group: new snapshot
    assert (
        counts(applied, "lot_source_links") == lot_links + 1
    )  # only the new lot is linked
    assert third.written["account_activity"] == {"inserted": 1, "already_present": 1}
    assert third.written["Portfolio_Positions"] == {"skipped_unchanged": 1}
    assert counts(applied, "activities") == 2 and counts(applied, "accounts") == 1
    after = table_checksum(lconn, legacy_name)
    grown = ("account_activity", "open_lots")  # the two tables this test appended to
    assert {k: v for k, v in after.items() if k not in grown} == {
        k: v for k, v in before.items() if k not in grown
    }

    # evidence immutability: updates are refused by the DDL triggers
    import pymysql

    with pytest.raises(pymysql.MySQLError):
        _exec(admin, "UPDATE position_snapshots SET units = 1")


def test_compat_views_read_legacy_and_effective_generation(
    applied: Schemas, legacy
) -> None:
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    owner_id = str(uuid.uuid4())
    _exec(
        admin,
        "INSERT INTO owners (id, owner_id, label) VALUES (%s,%s,'synthetic')",
        (owner_id, owner_id),
    )
    run(applied, legacy_name, lconn, "synthetic")

    mig = mv.build_migration(legacy_name)
    grants = mig.grants().replace(migrate_core.DB, applied.core_db)  # type: ignore[misc]
    body = "\n".join(ln for ln in grants.splitlines() if not ln.startswith("--"))
    for stmt in [s.strip() for s in body.split(";") if s.strip()]:
        _exec(admin, stmt)
    scratch = dataclasses.replace(mig, database=applied.core_db)

    def connect(_db: str):
        conn = _connect(applied.cfg, applied.core_db)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    for _ in range(2):  # re-apply is a no-op
        assert (
            _migrate.run_migration(
                scratch, ["--apply", "--yes"], connect=connect, out=lines.append
            )
            == 0
        )
    try:
        assert _count(admin, "SELECT COUNT(*) FROM legacy_equity_grants") == 1
        # no effective generation yet: nothing is visible
        assert _count(admin, "SELECT COUNT(*) FROM compat_portfolio_positions") == 0
        snap, acct = _exec(
            admin,
            "SELECT id, account_id FROM account_snapshots WHERE resource='positions'",
        ).fetchone()
        receipt = _exec(admin, "SELECT id FROM ingest_receipts LIMIT 1").fetchone()[0]
        _exec(
            admin,
            "INSERT INTO canonical_generations (id, owner_id, account_id, resource,"
            " generation_no, snapshot_id, receipt_id, valid_as_of, published_at,"
            " effective_marker) VALUES (%s,%s,%s,'positions',1,%s,%s,%s,%s,1)",
            (str(uuid.uuid4()), owner_id, acct, snap, receipt, SNAP, SNAP),
        )
        rows = _exec(
            admin,
            "SELECT symbol, quantity, current_value, total_gain_loss, pct_gain_loss,"
            " basket_name FROM compat_portfolio_positions ORDER BY id",
        ).fetchall()
        assert len(rows) == 3
        aaa = [r for r in rows if r[0] == "AAA"][0]
        assert aaa[1] == D("10.5") and aaa[3] == D("1000.1234") - D("946.2957")
        assert aaa[4] is None and aaa[5] == ""
        bbb = [r for r in rows if r[0] == "BBB"][0]
        assert bbb[3] is None or bbb[3] == 0  # reported zero value and zero cost
    finally:
        for name in reversed(mv.view_names()):
            _exec(admin, f"DROP VIEW IF EXISTS {name}")
        _exec(admin, "DROP USER IF EXISTS 'pdp_view_definer'@'localhost'")


def _statements(text: str) -> list[str]:
    body = "\n".join(ln for ln in text.splitlines() if not ln.startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


def test_importer_and_view_creator_work_with_only_the_emitted_grants(
    applied: Schemas, legacy
) -> None:
    """Apply as users holding exactly the emitted roles (never root)."""
    import pymysql
    from portfolio_utils.portfolio_db.migrate_core import DB

    from .test_ddl_live_smoke import _user_for

    legacy_name, _ = legacy
    tag = applied.tag
    admin = applied.admin(applied.core_db)
    owner_id = str(uuid.uuid4())
    _exec(
        admin,
        "INSERT INTO owners (id, owner_id, label) VALUES (%s,%s,'synthetic')",
        (owner_id, owner_id),
    )
    mig = mv.build_migration(legacy_name)

    def scoped(text: str) -> str:
        text = text.replace(DB, applied.core_db)
        for role in ("pdp_legacy_importer", "pdp_view_creator", "pdp_reader"):
            text = text.replace(f"'{role}'", f"'{tag}_{role}'")
        return text

    emitted = "\n".join(
        [li.grants_sql(legacy_name), mig.grants()]  # type: ignore[misc]
    )
    for stmt in _statements(scoped(emitted)):
        _exec(admin, stmt)
    importer = _user_for(admin, applied.cfg, tag, "legacy_importer")
    creator = _user_for(admin, applied.cfg, tag, "view_creator")
    reader = _user_for(admin, applied.cfg, tag, "reader")
    applied.users += [importer[0], creator[0], reader[0]]
    try:
        # importer: read-only legacy (no database selected), INSERT-only canonical
        def run_as_importer() -> li.Report:
            lconn = _connect(applied.cfg, None, *importer)
            wconn = _connect(applied.cfg, applied.core_db, *importer)
            wconn.autocommit(False)
            try:
                return li.run_import(
                    li.LegacyReader(lconn, legacy_name), wconn, owner_label="synthetic"
                )
            finally:
                lconn.close()
                wconn.close()

        first = run_as_importer()
        assert first.written["Portfolio_Positions"]["inserted"] == 3
        assert all(
            v == {"skipped_unchanged": 1} for v in run_as_importer().written.values()
        )
        probe = _connect(applied.cfg, None, *importer)
        for sql in (
            f"SELECT * FROM `{legacy_name}`.equity_grants",
            f"SELECT description FROM `{legacy_name}`.realized_lots",
            f"UPDATE `{legacy_name}`.open_lots SET quantity = 1",
            f"DELETE FROM `{legacy_name}`.open_lots",
            f"UPDATE `{applied.core_db}`.accounts SET lifecycle = 'closed'",
            f"DELETE FROM `{applied.core_db}`.activities",
            f"INSERT INTO `{applied.core_db}`.owners (id, owner_id, label)"
            " VALUES ('x','x','y')",
        ):
            with pytest.raises(pymysql.MySQLError) as info:
                _exec(probe, sql)
            assert info.value.args[0] in (1142, 1143, 1044, 1045), sql
        probe.close()

        # view creator: only CREATE VIEW (+ SET_USER_ID), not root
        scratch = dataclasses.replace(mig, database=applied.core_db)

        def connect(_db: str):
            conn = _connect(applied.cfg, applied.core_db, *creator)
            conn.autocommit(False)
            return conn

        for _ in range(2):  # re-apply is a no-op
            assert (
                _migrate.run_migration(
                    scratch,
                    ["--apply", "--yes"],
                    connect=connect,
                    out=lambda _line: None,
                )
                == 0
            )
        for stmt in _statements(scoped(mig.table_grants())):  # type: ignore[misc]
            _exec(admin, stmt)  # phase 2: after the views exist
        # reader holds a view SELECT only; the locked definer supplies the rest
        rconn = _connect(applied.cfg, applied.core_db, *reader)
        assert _count(rconn, "SELECT COUNT(*) FROM legacy_equity_grants") == 1
        assert _count(rconn, "SELECT COUNT(*) FROM compat_portfolio_positions") == 0
        with pytest.raises(pymysql.MySQLError):
            _exec(rconn, f"SELECT 1 FROM `{legacy_name}`.equity_grants")
        rconn.close()
    finally:
        _exec(admin, "DROP USER IF EXISTS 'pdp_view_definer'@'localhost'")
        _exec(admin, f"DROP ROLE IF EXISTS '{tag}_pdp_view_creator'")

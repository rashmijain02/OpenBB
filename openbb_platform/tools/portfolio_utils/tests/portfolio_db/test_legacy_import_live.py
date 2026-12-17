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


KEY = b"live-test-account-key-0123456789ab"


def run(
    applied: Schemas,
    legacy_name: str,
    legacy_conn_,
    owner: str,
    reader_cls=li.LegacyReader,
) -> li.Report:
    del legacy_conn_  # the importer gets its own session; it turns READ ONLY on
    writer = _connect(applied.cfg, applied.core_db)
    writer.autocommit(False)
    reader_conn = _connect(applied.cfg, legacy_name)
    reader_conn.autocommit(False)  # as the CLI does: REPEATABLE READ snapshot
    try:
        return li.run_import(
            reader_cls(reader_conn, legacy_name),
            writer,
            owner_label=owner,
            account_key=KEY,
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
        assert _count(admin, "SELECT COUNT(*) FROM legacy_bank_transactions") == 0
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
                    li.LegacyReader(lconn, legacy_name),
                    wconn,
                    owner_label="synthetic",
                    account_key=KEY,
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
        assert _count(rconn, "SELECT COUNT(*) FROM legacy_bank_transactions") == 0
        with pytest.raises(pymysql.MySQLError):
            _exec(rconn, f"SELECT 1 FROM `{legacy_name}`.equity_grants")
        rconn.close()
    finally:
        _exec(admin, "DROP USER IF EXISTS 'pdp_view_definer'@'localhost'")
        _exec(admin, f"DROP ROLE IF EXISTS '{tag}_pdp_view_creator'")


# ---- review fixes: identity, two owners, SC-008 ------------------------------------

LABEL_X = "Individual - TOD (X12345678)"  # masks to "Account (****5678)"
LABEL_A = "A99995678"  # sorts before LABEL_X, masks to the SAME display label
PROV_COLS = (
    "source_file_sha256, source_line, import_receipt_id, importer, importer_version"
)


def make_owner(admin, label: str) -> str:
    owner_id = str(uuid.uuid4())
    _exec(
        admin,
        "INSERT INTO owners (id, owner_id, label) VALUES (%s,%s,%s)",
        (owner_id, owner_id, label),
    )
    return owner_id


def add_position(conn, label: str, symbol: str) -> None:
    _exec(
        conn,
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol,"
        " quantity, current_value) VALUES (%s,%s,%s,'2.0000','20.0000')",
        (SNAP, label, symbol),
    )
    conn.commit()


def add_activity(conn, label: str, fingerprint: str) -> None:
    _exec(
        conn,
        "INSERT INTO account_activity (institution, account_name, account_type,"
        " trade_date, action, action_text, symbol, amount, fingerprint,"
        f" {PROV_COLS}) VALUES ('fidelity',%s,'taxable','2025-07-01','dividend',"
        "'DIVIDEND','AAA','1.00',%s,%s,%s,%s,%s,%s)",
        (label, fingerprint, *PROV),
    )
    conn.commit()


def test_masked_label_collision_never_redirects_rows(applied: Schemas, legacy) -> None:
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    owner_id = make_owner(admin, "synthetic")
    run(applied, legacy_name, lconn, "synthetic")
    x_id = _exec(
        admin, "SELECT id FROM accounts WHERE masked_label = 'Account (****5678)'"
    ).fetchone()[0]
    assert counts(applied, "accounts") == 1

    # run 2: a new raw reference that sorts first and masks identically, plus a
    # new activity for the original account
    add_position(lconn, LABEL_A, "CCC")
    add_activity(lconn, LABEL_X, "7" * 64)
    second = run(applied, legacy_name, lconn, "synthetic")

    assert not any("label_collision" in k for t in second.tables.values() for k in t)
    assert second.written["account_activity"]["inserted"] == 1
    assert counts(applied, "accounts") == 2
    labels = [r[0] for r in _exec(admin, "SELECT masked_label FROM accounts")]
    assert "Account (****5678)" in labels and len(set(labels)) == 2
    assert all(len(re.findall(r"\d", x)) <= 4 for x in labels)
    # X still owns its original id, and the new X activity landed on X, not on A
    assert (
        _exec(
            admin, "SELECT id FROM accounts WHERE masked_label = 'Account (****5678)'"
        ).fetchone()[0]
        == x_id
    )
    on_x = _count(
        admin, "SELECT COUNT(*) FROM activities WHERE account_id = %s", (x_id,)
    )
    assert on_x == 2  # the original buy and the new dividend
    a_rows = _count(
        admin,
        "SELECT COUNT(*) FROM account_snapshots WHERE account_id <> %s",
        (x_id,),
    )
    assert a_rows == 1  # A's own position snapshot
    keys = [r[0] for r in _exec(admin, "SELECT source_key FROM account_source_links")]
    assert all(k.startswith(f"csv_legacy:{owner_id}:") for k in keys)
    assert not any("5678" in k for k in keys)  # no label digits in any key


def test_two_owners_with_colliding_masked_labels_both_import(
    applied: Schemas, legacy
) -> None:
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    owner_a = make_owner(admin, "owner-a")
    owner_b = make_owner(admin, "owner-b")
    first = run(applied, legacy_name, lconn, "owner-a")
    second = run(applied, legacy_name, lconn, "owner-b")  # was error 1062
    assert first.written["open_lots"]["inserted"] == 1
    assert second.written["open_lots"]["inserted"] == 1
    assert second.written["realized_lots"]["inserted"] == 1
    for owner in (owner_a, owner_b):
        assert (
            _count(admin, "SELECT COUNT(*) FROM accounts WHERE owner_id=%s", (owner,))
            == 1
        )
        assert (
            _count(
                admin,
                "SELECT COUNT(*) FROM lot_source_links WHERE owner_id=%s",
                (owner,),
            )
            == 2  # one open, one realized
        )
    # each owner's account has its own identity key
    keys = {r[0] for r in _exec(admin, "SELECT source_key FROM account_source_links")}
    assert len(keys) == 2
    # re-running either owner is still a no-op
    again = run(applied, legacy_name, lconn, "owner-b")
    assert all(v == {"skipped_unchanged": 1} for v in again.written.values())


class RacingReader(li.LegacyReader):
    """Insert a legacy row between the read-time and the after-import checksum."""

    table = "open_lots"

    def __init__(self, conn, schema, cfg=None):
        super().__init__(conn, schema)
        self._reads = 0
        self._cfg = cfg

    def rows(self, table):  # noqa: D102
        if table == self.table:
            self._reads += 1
            if self._reads == 2:
                other = _connect(self._cfg, self.schema)
                self.race(other)
                other.commit()
                other.close()
        return super().rows(table)

    def race(self, other):
        """Add a legacy open lot (the default race)."""
        _exec(
            other,
            "INSERT INTO open_lots (institution, snapshot_date, account_name,"
            " account_type, symbol, date_acquired, quantity, term, fingerprint,"
            f" {PROV_COLS}) VALUES ('fidelity','2026-01-05',%s,'taxable','AAA',"
            "'2022-02-02','1','LT',%s,%s,%s,%s,%s,%s)",
            (LABEL_X, "6" * 64, *PROV),
        )


class RacingPositions(RacingReader):
    """Change the FIRST table (Portfolio_Positions) while the import runs."""

    table = "Portfolio_Positions"

    def race(self, other):
        """Add a position row."""
        add_position(other, LABEL_X, "ZZZ")


def test_source_changed_during_import_is_rejected_not_accepted(
    applied: Schemas, legacy
) -> None:
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    make_owner(admin, "synthetic")

    def racing(conn, schema):
        return RacingReader(conn, schema, applied.cfg)

    report = run(applied, legacy_name, lconn, "synthetic", reader_cls=racing)
    assert report.source_changed
    assert report.written["open_lots"] == {"source_changed_during_import": 1}
    assert report.written["Portfolio_Positions"]["inserted"] == 3  # others accepted
    assert counts(applied, "open_lot_snapshots") == 0  # rolled back
    runs = {r[0] for r in _exec(admin, "SELECT legacy_table FROM legacy_import_runs")}
    assert "open_lots" not in runs and "Portfolio_Positions" in runs
    status = _exec(
        admin,
        "SELECT status, record_counts FROM ingest_receipts WHERE target = %s",
        ("legacy_import:open_lots",),
    ).fetchall()
    assert [r[0] for r in status] == ["rejected"]
    assert "source_changed_during_import" in str(status[0][1])
    ok = _exec(
        admin,
        "SELECT record_counts FROM ingest_receipts WHERE target = %s",
        ("legacy_import:account_activity",),
    ).fetchone()[0]
    assert "source_checksum_before" in str(ok) and "source_checksum_after" in str(ok)

    # a quiet re-run accepts the table (with the row the race added)
    again = run(applied, legacy_name, lconn, "synthetic")
    assert not again.source_changed and again.written["open_lots"]["inserted"] == 2


def test_first_table_changing_does_not_poison_later_tables(
    applied: Schemas, legacy
) -> None:
    """A rollback must drop cached account ids (else fk 1452 on later tables)."""
    legacy_name, lconn = legacy
    admin = applied.admin(applied.core_db)
    make_owner(admin, "synthetic")

    def racing(conn, schema):
        return RacingPositions(conn, schema, applied.cfg)

    report = run(applied, legacy_name, lconn, "synthetic", reader_cls=racing)
    assert report.source_changed
    assert report.written["Portfolio_Positions"] == {"source_changed_during_import": 1}
    assert report.written["account_activity"]["inserted"] >= 1
    assert report.written["open_lots"]["inserted"] >= 1
    assert counts(applied, "activities") >= 1
    assert counts(applied, "accounts") == 1

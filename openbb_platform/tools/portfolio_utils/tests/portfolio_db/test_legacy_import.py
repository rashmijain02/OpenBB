"""FS-012b legacy import: row mapping, dry-run safety, idempotent writer SQL (#1553).

Synthetic fixtures only. The writer is exercised against a recording fake cursor
(SQL text and bound values); the opt-in live test runs it on a throwaway MySQL.
"""

# ruff: noqa: D101, D102, D103, S101, S608

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db import legacy_import as li

D = Decimal
NOW = datetime(2026, 1, 5, 10, 0, 0)


def pos_row(**kw):
    row = {
        "id": 1,
        "snapshot_date": NOW,
        "account_name": "Individual - TOD (X12345678)",
        "basket_name": "",
        "symbol": "AAA",
        "description": "Alpha Corp",
        "acquired": date(2024, 3, 1),
        "term": "Long",
        "current_value": D("1000.1234"),
        "quantity": D("10.5000"),
        "avg_cost_basis": D("90.1234"),
        "cost_basis_total": D("946.2957"),
        "share_source": "",
        "created_at": NOW,
    }
    row.update(kw)
    return row


def act_row(**kw):
    row = {
        "id": 7,
        "institution": "Fidelity",
        "account_name": "Roth IRA (Z999)",
        "trade_date": date(2025, 5, 5),
        "settle_date": None,
        "action": "buy",
        "action_text": "YOU BOUGHT",
        "symbol": "AAA",
        "description": "Alpha",
        "quantity": D("1.000001"),
        "price": D("10.123456"),
        "commission": None,
        "fees": D("0.00"),
        "accrued_interest": None,
        "amount": D("-10.12"),
        "currency": "USD",
        "fingerprint": "f" * 64,
        "created_at": NOW,
    }
    row.update(kw)
    return row


def test_decimals_are_exact_and_zero_is_a_value():
    prep = li.prepare_positions(
        [pos_row(quantity=D("0.0000"), avg_cost_basis=D("0.0000"))]
    )
    rec = prep.groups[0]["rows"][0]
    assert rec["units"] == D("0") and rec["units_state"] == "value"
    assert rec["cost_basis_total"] == D("946.2957")  # not rounded
    assert prep.zero_default["quantity"] == 1
    assert prep.zero_default["avg_cost_basis"] == 1


def test_null_is_absent_and_price_is_absent_for_positions():
    prep = li.prepare_activities([act_row()])
    rec = prep.records[0]
    assert rec["commission"] is None and rec["commission_state"] == "absent"
    assert rec["fee"] == D("0.00") and rec["fee_state"] == "value"
    assert rec["activity_class"] == "trade_buy"
    pos = li.prepare_positions([pos_row()]).groups[0]["rows"][0]
    assert pos["price"] is None and pos["price_state"] == "absent"
    assert pos["row_kind"] == "legacy_lot_row"


def test_unreported_currency_is_xxx_never_usd():
    assert li._ccy(None) == "XXX" and li._ccy("  ") == "XXX"
    assert li._ccy("eur") == "EUR"
    with pytest.raises(li.Reject):
        li._ccy("US")
    lots = li.prepare_open_lots(
        [
            {
                "id": 1,
                "institution": "fidelity",
                "snapshot_date": date(2026, 1, 1),
                "account_name": "A (1)",
                "symbol": "AAA",
                "date_acquired": date(2020, 1, 1),
                "quantity": D("2"),
                "cost_basis": None,
                "cost_per_share": None,
                "current_value": D("5.00"),
                "unrealized_gain": None,
                "term": "",
                "fingerprint": "a" * 64,
                "created_at": NOW,
            }
        ]
    )
    assert lots.groups[0]["rows"][0]["currency"] == "XXX"


def test_excess_scale_or_precision_is_rejected_not_rounded():
    with pytest.raises(li.Reject):
        li.fit(D("1.000000000001"), li.PRICE)  # 12 dp > 10
    with pytest.raises(li.Reject):
        li.fit(D("1" * 17), li.MONEY)
    assert li.fit(D("1.12000000000"), li.PRICE) == D("1.12000000000")  # trailing 0s ok
    prep = li.prepare_activities([act_row(quantity=D("1" * 20))])
    assert prep.rejects["decimal_capacity"] == 1 and not prep.records


def test_rejects_are_counted_by_fixed_reason():
    prep = li.prepare_positions(
        [
            pos_row(id=1),
            pos_row(id=2, basket_name="b"),
            pos_row(id=3, symbol=""),
            pos_row(id=4, account_name=""),
            pos_row(id=5, snapshot_date=None),
        ]
    )
    assert dict(prep.rejects) == {
        "basket_row": 1,
        "no_symbol": 1,
        "no_account_label": 1,
        "no_snapshot_date": 1,
    }
    assert prep.eligible == 1


def test_discriminator_is_stable_without_ids_and_candidate_ignores_ids():
    rows = [pos_row(id=1), pos_row(id=2)]  # identical lots
    a = li.prepare_positions(rows).groups[0]
    b = li.prepare_positions([pos_row(id=90), pos_row(id=91)]).groups[0]
    assert [r["position_discriminator"] for r in a["rows"]] == [
        "2024-03-01#0",
        "2024-03-01#1",
    ]
    assert a["candidate_sha256"] == b["candidate_sha256"]
    changed = li.prepare_positions([pos_row(id=1, quantity=D("11"))]).groups[0]
    assert changed["candidate_sha256"] != a["candidate_sha256"]


def test_action_rule_and_unclassified():
    assert li.prepare_activities([act_row(action="weird")]).records[0][
        "activity_class"
    ] == (li.UNCLASSIFIED)
    long = li.prepare_activities([act_row(action_text="x" * 65)])
    assert long.rejects["text_capacity"] == 1  # never truncated


KEY = b"k" * 32


def test_account_identity_is_a_keyed_digest_not_the_label():
    refs = li.AccountRefs(KEY)
    raw = "Individual - TOD (X12345678)"
    digest = refs.digest(raw)
    assert re.fullmatch(r"[0-9a-f]{64}", digest) and "12345678" not in digest
    assert digest == li.AccountRefs(KEY).digest(raw)  # stable across runs
    assert digest != li.AccountRefs(b"j" * 32).digest(raw)  # key-dependent
    with pytest.raises(ValueError):
        li.AccountRefs(b"short")


def test_digest_is_isolated_per_owner():
    raw = "Individual - TOD (X12345678)"
    one = li.AccountRefs(KEY, "owner-1").digest(raw)
    two = li.AccountRefs(KEY, "owner-2").digest(raw)
    assert one != two
    assert one == li.AccountRefs(KEY, "owner-1").digest(raw)
    # fields are separated: (owner "a", ref "bc") never equals (owner "ab", ref "c")
    assert li.AccountRefs(KEY, "a").digest("bc") != li.AccountRefs(KEY, "ab").digest(
        "c"
    )


def test_same_masked_label_stays_two_identities_and_no_row_is_rejected():
    a = pos_row(id=1, account_name="Acct X12345678")
    b = pos_row(id=2, account_name="Other A99995678", symbol="BBB")
    prep, _, displays = li.plan(
        li.LegacyReader(_reader_conn([a, b]), "s"), li.AccountRefs(KEY)
    )
    groups = prep[0].groups
    assert len(groups) == 2 and not prep[0].rejects
    assert len({g["acct"] for g in groups}) == 2
    assert all(len(re.findall(r"\d", v)) <= 4 for v in displays.values())
    assert "12345678" not in "".join(displays.values())
    # the account is part of the snapshot hash (same rows, other account => other hash)
    same = [
        pos_row(id=1, account_name="Acct X12345678"),
        pos_row(id=2, account_name="Z X87654321"),
    ]
    g2 = li.plan(li.LegacyReader(_reader_conn(same), "s"), li.AccountRefs(KEY))[0][
        0
    ].groups
    assert g2[0]["candidate_sha256"] != g2[1]["candidate_sha256"]


def _reader_conn(pos_rows):
    def script(sql, args):
        if "Portfolio_Positions" in sql:
            cols = li.LEGACY_COLUMNS["Portfolio_Positions"]
            return [tuple(r[c] for c in cols) for r in pos_rows]
        return []

    return FakeConn(script)


def test_display_collision_gets_letter_suffix_and_owner_qualified_link():
    taken = {"Account (****5678)"}

    def script(sql, args):
        if sql.startswith("SELECT 1 FROM accounts"):
            return [(1,)] if args[1] in taken else []
        return []

    conn = FakeConn(script)
    w = li.Writer(conn, "owner-1", "default")
    w.household_id = "hh"
    acct = "ab" * 32
    w.account(acct, "Account (****5678)", "fidelity")
    inserts = {s.split()[2]: a for s, a in conn.log if s.startswith("INSERT")}
    assert inserts["accounts"][5] != "Account (****5678)"  # masked_label differs
    assert re.fullmatch(r"Account \(\*\*\*\*5678\) \([a-z]+\)", inserts["accounts"][5])
    link = inserts["account_source_links"]
    assert f"csv_legacy:owner-1:{acct}" in link


def test_lot_keys_are_owner_qualified():
    conn = FakeConn(lambda sql, args: [])
    w = li.Writer(conn, "owner-9", "default")
    w.instruments["AAA"] = "inst"
    rec = li.prepare_realized_lots(
        [
            {
                "id": 1,
                "institution": "fidelity",
                "account_name": "A (1)",
                "symbol": "AAA",
                "cusip": "",
                "quantity": D("1"),
                "date_acquired": None,
                "date_sold": date(2025, 1, 1),
                "proceeds": D("1.00"),
                "cost_basis": None,
                "gain": None,
                "term": "",
                "wash_disallowed": None,
                "fingerprint": "c" * 64,
                "created_at": NOW,
            }
        ]
    ).records[0]
    w.accounts["x"] = "acct"
    w.realized_lots([{**rec, "acct": "x"}])
    keys = [a for s, a in conn.log if s.startswith("INSERT INTO lot_source_links")]
    assert keys and f"csv_legacy:owner-9:{'c' * 64}" in keys[0]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows: list = []

    def execute(self, sql, args=None):
        self.conn.log.append((sql, args))
        self.rows = list(self.conn.script(sql, args))

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, script=lambda sql, args: []):
        self.log: list = []
        self.script = script
        self.closed = False
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def legacy_conn():
    def script(sql, args):
        if "Portfolio_Positions" in sql:
            cols = li.LEGACY_COLUMNS["Portfolio_Positions"]
            return [tuple(pos_row()[c] for c in cols)]
        if "account_activity" in sql:
            cols = li.LEGACY_COLUMNS["account_activity"]
            return [tuple(act_row()[c] for c in cols)]
        return []

    return FakeConn(script)


def test_dry_run_is_select_only_counts_only_and_never_touches_target(capsys):
    legacy = legacy_conn()
    lines: list[str] = []

    def no_target(_db):
        raise AssertionError("dry run must not connect to the canonical database")

    code = li.main(
        ["--legacy-schema", "legacy_src", "--owner-label", "o"],
        legacy_connect=lambda _db: legacy,
        account_key=KEY,
        target_connect=no_target,
        out=lines.append,
    )
    assert code == 0 and legacy.closed
    for sql, _ in legacy.log:
        assert re.match(r"\s*(SELECT|SET SESSION TRANSACTION READ ONLY)", sql, re.I)
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE)\b", sql, re.I)
    text = "\n".join(lines)
    assert "mode: dry run" in text and "Portfolio_Positions: read=1 eligible=1" in text
    for secret in ("AAA", "Alpha", "X12345678", "Roth", "1000.1234", "ffff"):
        assert secret not in text  # no row values, labels or symbols


def test_refuses_bad_targets_and_schema():
    out: list[str] = []
    base = ["--owner-label", "o"]
    for argv in (
        ["--legacy-schema", "s", "--database", "openbb_fmp_cache_test"],
        ["--legacy-schema", "s", "--database", "openbb_snaptrade_cache"],
        ["--legacy-schema", "openbb_portfolio"],
        ["--legacy-schema", "bad;drop"],
        ["--legacy-schema", "openbb_snaptrade_cache"],
    ):
        assert li.main(argv + base, out=out.append) == 2
    assert (
        li.main(
            ["--legacy-schema", "s", "--apply", *base],
            confirm=lambda _p: "nope",
            out=out.append,
        )
        == 2
    )


def test_legacy_reader_rejects_writes():
    conn = FakeConn()
    reader = li.LegacyReader(conn, "src")
    with pytest.raises(RuntimeError):
        reader._run("DELETE FROM x")
    with pytest.raises(ValueError):
        li.LegacyReader(conn, "bad`name")
    with pytest.raises(ValueError):
        reader.rows("equity_grants")


def test_writer_emits_only_select_and_insert_and_skips_existing():
    def script(sql, args):
        if sql.startswith("SELECT id FROM households"):
            return [("hh",)]
        if sql.startswith("SELECT source_key FROM activity_source_links"):
            return [(f"csv_legacy:{'f' * 64}",)]  # already imported
        return []

    conn = FakeConn(script)
    w = li.Writer(conn, "owner", "default")
    w.ensure_household()
    rec = {**li.prepare_activities([act_row()]).records[0], "acct": "L"}
    assert w.activities([rec]) == 0
    assert not [s for s, _ in conn.log if s.startswith("INSERT")]
    for sql, _ in conn.log:
        assert re.match(r"\s*(SELECT|INSERT)\b", sql)


def test_snapshot_group_not_rewritten_when_candidate_exists():
    def script(sql, args):
        return [("snap",)] if "FROM account_snapshots" in sql else []

    conn = FakeConn(script)
    w = li.Writer(conn, "owner", "default")
    w.accounts["L"] = "acct"
    grp = li.prepare_positions([pos_row()]).groups[0]
    grp["acct"] = "L"
    assert w.snapshot_groups([grp], "Portfolio_Positions") == 0
    assert not [s for s, _ in conn.log if s.startswith("INSERT")]


def test_unchanged_table_is_skipped_via_run_ledger():
    def script(sql, args):
        if "legacy_import_runs" in sql:
            return [(1,)]
        if sql.startswith("SELECT id FROM owners"):
            return [("owner",)]
        if sql.startswith("SELECT id FROM households"):
            return [("hh",)]
        return []

    target = FakeConn(script)
    report = li.run_import(
        legacy_conn_reader(), target, owner_label="o", account_key=KEY
    )
    assert all(v == {"skipped_unchanged": 1} for v in report.written.values())
    assert not [s for s, _ in target.log if s.startswith("INSERT")]


def legacy_conn_reader():
    return li.LegacyReader(legacy_conn(), "src")


def test_missing_owner_aborts_without_writes():
    target = FakeConn(lambda sql, args: [])
    with pytest.raises(li.MissingOwner):
        li.run_import(
            legacy_conn_reader(), target, owner_label="nobody", account_key=KEY
        )
    assert not [s for s, _ in target.log if s.startswith("INSERT")]


def test_table_fingerprint_changes_with_content():
    rows = [pos_row(id=1), pos_row(id=2)]
    base = li.table_fingerprint(rows)
    assert base[:2] == (2, 2)
    assert li.table_fingerprint([pos_row(id=1), pos_row(id=2, quantity=D("9"))]) != base


def _importer_grant_lines() -> list[str]:
    from portfolio_utils.portfolio_db import (
        migrate_core,
        migrate_facts,
        migrate_publication,
    )

    lines = [li.grants_sql("legacy_src")]
    for mod in (migrate_core, migrate_facts, migrate_publication):
        text = mod.MIGRATION.table_grants()  # type: ignore[misc]
        lines.append(text)
    return [
        ln
        for block in lines
        for ln in block.splitlines()
        if "'pdp_legacy_importer'" in ln and ln.startswith("GRANT")
    ]


def test_importer_grants_are_read_only_on_legacy_and_cover_every_insert():
    import inspect

    grants = _importer_grant_lines()
    legacy = [g for g in grants if "`legacy_src`" in g]
    assert len(legacy) == len(li.LEGACY_TABLES)
    for g in legacy:
        assert g.startswith("GRANT SELECT (") and "INSERT" not in g
    for table in li.LEGACY_TABLES:
        cols = ", ".join(f"`{c}`" for c in li.LEGACY_COLUMNS[table])
        assert any(f"({cols}) ON `legacy_src`.`{table}`" in g for g in legacy)
    for g in grants:
        assert not re.search(r"UPDATE|DELETE|ALL PRIVILEGES|GRANT OPTION|\*\.\*", g)
    assert any(g.endswith("owners TO 'pdp_legacy_importer';") for g in grants)
    inserted = {
        m.group(1)
        for m in re.finditer(
            r'self\.insert\(\s*"(\w+)"', inspect.getsource(li.Writer), re.S
        )
    }
    granted = {
        m.group(1)
        for g in grants
        for m in [re.match(r"GRANT SELECT, INSERT ON \w+\.(\w+) ", g)]
        if m
    }
    assert inserted and inserted <= granted, inserted - granted


def test_emit_grants_needs_no_connection_or_owner(capsys):
    out: list[str] = []

    def boom(_db):
        raise AssertionError("no connection")

    code = li.main(
        ["--legacy-schema", "legacy_src", "--emit-grants"],
        legacy_connect=boom,
        target_connect=boom,
        out=out.append,
    )
    assert code == 0 and "GRANT SELECT (" in out[0]


def test_apply_without_a_key_file_is_refused_and_key_is_not_printed(monkeypatch):
    monkeypatch.delenv(li.ACCOUNT_KEY_ENV, raising=False)
    out: list[str] = []
    code = li.main(
        ["--legacy-schema", "s", "--owner-label", "o", "--apply", "--yes"],
        out=out.append,
    )
    assert code == 2 and li.ACCOUNT_KEY_ENV in out[0]
    monkeypatch.setenv(li.ACCOUNT_KEY_ENV, "does-not-exist")
    assert (
        li.main(
            ["--legacy-schema", "s", "--owner-label", "o", "--apply", "--yes"],
            out=out.append,
        )
        == 2
    )


def test_source_changed_receipt_is_rejected_and_never_a_run_row():
    conn = FakeConn(lambda sql, args: [])
    w = li.Writer(conn, "owner", "default")
    w.record_source_changed("open_lots", (2, 2, "a" * 64), (3, 3, "b" * 64))
    inserts = [(s, a) for s, a in conn.log if s.startswith("INSERT")]
    assert len(inserts) == 1 and "ingest_receipts" in inserts[0][0]
    assert "rejected" in inserts[0][1]
    assert "legacy_import_runs" not in "".join(s for s, _ in conn.log)


def test_report_warns_with_counts_only_when_source_changed():
    report = li.Report(apply=True, source_changed=True)
    report.written["open_lots"] = {"source_changed_during_import": 1}
    text = "\n".join(report.lines())
    assert "warning: source_changed_during_import" in text
    assert "written open_lots: source_changed_during_import=1" in text

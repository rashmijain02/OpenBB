"""Sweep classification migration (#1634): SQL text only, no database.

The live test (``test_sweep_classification_live.py``) proves the same rules on
a throwaway MySQL 8.4 as the restricted roles.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_facts as mf,
    migrate_sweep_classification as m,
    sweep_classification as sc,
)


def _ddl(name: str) -> str:
    return {t.name: t.ddl for t in m.MIGRATION.tables}[name]


def _run(argv: list[str], **kw) -> tuple[int, str]:
    lines: list[str] = []
    code = m.run(argv, out=lines.append, **kw)
    return code, "\n".join(lines)


def test_requires_facts_and_targets_the_portfolio_schema():
    assert m.MIGRATION.requires == ((mf.MIGRATION_NAME, mf.MIGRATION_VERSION),)
    assert m.MIGRATION.database == "openbb_portfolio"


def test_table_is_owner_scoped_effective_dated_and_keyed_by_instrument():
    ddl = _ddl(m.TABLE)
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {m.TABLE}")
    assert "fk_sweep_classifications_owner" in ddl
    assert "counted_in_cash ENUM('yes', 'no', 'unresolved') NOT NULL" in ddl
    assert "effective_from DATE NOT NULL" in ddl
    assert "decided_by ENUM('owner')" in ddl
    assert "REFERENCES accounts" in ddl and "REFERENCES instruments" in ddl
    # no amount, label or symbol column
    assert not re.search(r"\b(amount|market_value|label|symbol)\b", ddl)
    for t in m.MIGRATION.tables:
        assert not re.search(r"\b(DROP|TRUNCATE|DELETE FROM)\b", t.ddl), t.name


def test_rows_are_append_only():
    for event in ("UPDATE", "DELETE"):
        name = f"trg_{m.TABLE}_b{event[0].lower()}"
        ddl = _ddl(name)
        assert f"BEFORE {event} ON {m.TABLE}" in ddl
        assert "SIGNAL SQLSTATE '45000'" in ddl
        assert {t.name: t.guard for t in m.MIGRATION.tables}[name] is not None


def test_insert_columns_match_the_writer_and_the_table():
    ddl = _ddl(m.TABLE)
    for col in m.INSERT_COLUMNS:
        assert re.search(rf"\b{col}\b", ddl), col
    insert = sc._INSERT_SQL  # pylint: disable=protected-access
    cols = insert.split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
    assert tuple(cols) == m.INSERT_COLUMNS
    assert m.VALUES == sc.SWEEP_VALUES


def test_grants_are_least_privilege():
    code, text = _run(["--emit-grants=tables"])
    assert code == 0
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    body = "\n".join(grants)
    assert not re.search(r"\b(DELETE|DROP|ALTER|LOCK TABLES|ALL|GRANT OPTION)\b", body)
    assert not re.search(r"\bUPDATE\b", body)
    assert "*.*" not in body and "openbb_fmp" not in body
    writer = [g for g in grants if g.endswith(f"TO '{m.WRITER_ROLE}';")]
    reader = [g for g in grants if g.endswith(f"TO '{m.READER_ROLE}';")]
    assert len(writer) + len(reader) == len(grants)
    cols = ", ".join(m.INSERT_COLUMNS)
    assert (
        f"GRANT INSERT ({cols}) ON openbb_portfolio.{m.TABLE} TO 'pdp_owner_control';"
        in writer
    )
    # the writer has no table-level INSERT anywhere
    assert not [g for g in writer if re.match(r"GRANT [^(]*\bINSERT ON", g)]
    for table in m.WRITER_READ_COLUMNS:
        line = next(g for g in writer if f".{table} " in g)
        assert line.startswith("GRANT SELECT (")
    assert reader == [f"GRANT SELECT ON openbb_portfolio.{m.TABLE} TO 'pdp_reader';"]


def test_dry_run_prints_ddl_and_never_connects():
    def boom(*_a, **_k):
        raise AssertionError("dry run must not connect")

    code, text = _run([], connect=boom)
    assert code == 0 and m.TABLE in text


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_fmp_cache"])
def test_refuses_the_live_fmp_schema(db):
    def boom(*_a, **_k):
        raise AssertionError("a refused target must not connect")

    code, _text = _run(["--database", db, "--apply", "--yes"], connect=boom)
    assert code == 2
    with pytest.raises(_migrate.TargetRefused):
        _migrate.resolve_target(db)


def test_readers_select_what_the_table_has():
    ddl = _ddl(m.TABLE)
    for col in ("account_id", "instrument_id", "counted_in_cash", "effective_from"):
        assert col in sc.RULES_SQL and col in ddl
    assert "decided_at" in sc.RULES_SQL

"""#1751: the erasure-era marker on the tombstone, offline.

An erasure that leaves a chain with no generation writes no
``erasure_restore`` interval, so the read API's pre-#1643 flag ``p`` (which
looked only at interval timing) stayed 1 for an owner with only backfill
intervals. ``migrate_erasure_era`` adds ``erasure_tombstones.erasure_era``
(default ``unproven``); the eraser writes ``intervals`` only when every
generation it deletes had its in-force period recorded, and ``p`` ignores
those tombstones. Old tombstones stay ``unproven`` (timing rule, fail-closed).

The MySQL behaviour is in ``test_erasure_era_live_1751.py``. All data is
synthetic.
"""

# pylint: disable=protected-access
# ruff: noqa: S101,S608,D103

from __future__ import annotations

from portfolio_utils.portfolio_db import (
    _migrate,
    erasure_mysql as em,
    migrate_activity_lifecycle as mal,
    migrate_erasure as me,
    migrate_erasure_era as mee,
)
from portfolio_utils.portfolio_db.read_api import repository as rr


def _alter() -> _migrate.Table:
    return next(t for t in mee.MIGRATION.tables if t.name == mee.ALTER.name)


# ---- the migration ------------------------------------------------------------------


def test_column_is_additive_instant_and_defaults_to_unproven():
    ddl = _alter().ddl
    assert ddl.startswith(f"ALTER TABLE {me.TOMBSTONES} ADD COLUMN {mee.COLUMN} ")
    assert "ENUM('unproven','intervals')" in ddl
    assert "NOT NULL DEFAULT 'unproven'" in ddl
    assert ddl.endswith("ALGORITHM=INSTANT")  # metadata only, no table copy
    assert "COPY" not in ddl and "UPDATE" not in ddl  # no backfill of old rows
    assert mee.DEFAULT == "unproven" and mee.PROVEN == "intervals"
    sql, params = _alter().guard
    assert "information_schema.COLUMNS" in sql
    assert params == (me.TOMBSTONES, mee.COLUMN)


def test_tombstone_triggers_are_verified_before_the_alter():
    """#1727: the append-only triggers (they make the column write-once) are
    redeclared with ``expect``, so ``--apply`` verifies their definition and
    refuses an undeclared trigger on the table before the ALTER.
    """
    names = [t.name for t in mee.MIGRATION.tables]
    assert names == ["trg_erasure_tombstones_bu", "trg_erasure_tombstones_bd", "alter"]
    originals = {t.name: t for t in me.TRIGGERS}
    for t in mee.MIGRATION.tables[:2]:
        assert t.expect is not None and t.expect.table == me.TOMBSTONES
        assert t == originals[t.name]  # same DDL and expected definition
    assert {"UPDATE", "DELETE"} == {t.expect.event for t in mee.MIGRATION.tables[:2]}


def test_allow_set_keeps_the_tombstone_triggers():
    """#1754: redeclaring is not retiring; no migration drops these names."""
    declared = _migrate.declared_portfolio_triggers()[me.TOMBSTONES]
    assert {"trg_erasure_tombstones_bu", "trg_erasure_tombstones_bd"} <= declared
    retired = _migrate.retired_portfolio_triggers()
    assert "trg_erasure_tombstones_bu" not in retired
    assert "trg_erasure_tombstones_bd" not in retired


def test_requires_the_activity_lifecycle_and_grants_the_reader_the_column():
    assert mee.MIGRATION.requires == ((mal.MIGRATION_NAME, mal.MIGRATION_VERSION),)
    lines: list[str] = []
    assert mee.run(["--emit-grants=tables"], out=lines.append) == 0
    text = "\n".join(lines)
    assert (
        f"GRANT SELECT ({mee.COLUMN}) ON openbb_portfolio.{me.TOMBSTONES} "
        "TO 'pdp_reader';" in text
    )
    for bad in ("UPDATE", "DELETE", "*.*", "GRANT OPTION", "ALL PRIVILEGES"):
        assert bad not in text.replace("--", "")
    lines = []
    assert mee.run(["--emit-grants=roles"], out=lines.append) == 0
    assert "CREATE ROLE IF NOT EXISTS 'pdp_reader'" in "\n".join(lines)


def test_dry_run_prints_ddl_and_never_connects():
    lines: list[str] = []

    def boom(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    assert mee.run([], connect=boom, out=lines.append) == 0
    assert any(mee.COLUMN in ln and "ALTER TABLE" in ln for ln in lines)


# ---- the read API's p flag ------------------------------------------------------------


def test_p_flag_ignores_tombstones_proven_by_intervals():
    sql = rr._HORIZON
    tomb = sql.split("FROM erasure_tombstones t", 1)[1]
    assert f"t.{mee.COLUMN} <> '{mee.PROVEN}'" in tomb
    # unmarked tombstones keep the #1734 timing rule (fail-closed)
    assert "w.opened_by <> 'backfill'" in tomb
    assert "w.in_force_from <= t.erased_at" in tomb


# ---- the eraser ---------------------------------------------------------------------


class _Cur:
    """Answer the interval count for the generations asked about."""

    def __init__(self, placed: set[str]) -> None:
        self.placed = placed
        self.calls: list[tuple[str, tuple]] = []
        self._row: tuple = (0,)

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.calls.append((sql, params))
        ids = params[1:]
        self._row = (len({g for g in ids if g in self.placed}),)

    def fetchone(self) -> tuple:
        return self._row


def test_era_is_intervals_only_when_every_erased_generation_was_placed():
    owner = "o1"
    cur = _Cur({"g1", "g2"})
    assert em.erasure_era(cur, owner, ["g1", "g2"], ["r1"]) == mee.PROVEN
    sql, params = cur.calls[0]
    assert "COUNT(DISTINCT generation_id)" in sql
    assert "canonical_generation_intervals" in sql
    assert params[0] == owner
    # one erased generation without an interval: not provable
    assert em.erasure_era(_Cur({"g1"}), owner, ["g1", "g2"], []) == mee.DEFAULT
    # revisions erased with no generation: not provable either
    assert em.erasure_era(_Cur(set()), owner, [], ["r1"]) == mee.DEFAULT
    # nothing canonical erased: nothing the intervals could miss
    assert em.erasure_era(_Cur(set()), owner, [], []) == mee.PROVEN


def test_era_query_is_chunked():
    gens = [f"g{i}" for i in range(1200)]
    cur = _Cur(set(gens))
    assert em.erasure_era(cur, "o1", gens, []) == mee.PROVEN
    assert len(cur.calls) > 1


def test_tombstone_insert_writes_the_era():
    sql = em.SQL_INSERT_TOMBSTONE
    assert sql.startswith("INSERT INTO erasure_tombstones (")
    cols = sql.split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
    assert cols[-1] == mee.COLUMN
    assert sql.count("%s") == len(cols)

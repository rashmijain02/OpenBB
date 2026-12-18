"""#1673 erasure re-point, offline: nearest surviving predecessor and the DDL.

A kept revision that supersedes an erased SnapTrade-only revision made the
erasure fail with 1451 (RESTRICT FK on ``supersedes_revision_id``). The eraser
now re-points the link, recorded in ``erasure_revision_repoints``. The live
behaviour is in ``test_erasure_repoint_live_1673.py``. All data is synthetic.
"""

# ruff: noqa: S101,D103

from __future__ import annotations

import re
from datetime import date, datetime, timezone

import pytest
from portfolio_utils.portfolio_db import (
    erasure_mysql as em,
    migrate_erasure_hardening as mh,
    migrate_erasure_repoint as mr,
    migrate_facts as mf,
)
from portfolio_utils.portfolio_db.publish import activities as ap


def test_kept_revision_over_an_erased_middle_points_to_the_survivor():
    # r1 (kept) <- r2 (erased) <- r3 (kept)
    assert em.nearest_survivors({"r2": "r1"}, [("a", "r3", "r2")]) == [
        ("a", "r3", "r2", "r1")
    ]


def test_several_erased_predecessors_are_skipped_and_none_left_is_null():
    erased = {"r2": "r1", "r3": "r2", "c1": None}
    refs = [("a", "r4", "r3"), ("c", "c2", "c1")]
    assert em.nearest_survivors(erased, refs) == [
        ("a", "r4", "r3", "r1"),
        ("c", "c2", "c1", None),
    ]
    # every predecessor erased: the link becomes NULL
    assert em.nearest_survivors({"r1": None, "r2": "r1"}, [("a", "r3", "r2")]) == [
        ("a", "r3", "r2", None)
    ]


def test_erased_referrers_and_unrelated_links_are_not_repointed():
    erased = {"r1": None, "r2": "r1"}
    refs = [("a", "r2", "r1"), ("a", "r9", "r8")]  # r2 goes too; r8 is kept
    assert not em.nearest_survivors(erased, refs)


def test_a_cycle_fails_closed():
    with pytest.raises(RuntimeError):
        em.nearest_survivors({"x": "y", "y": "x"}, [("a", "k", "x")])


def _facts_columns() -> list[str]:
    ddl = next(t.ddl for t in mf.TABLES if t.name == mr.REVISIONS)
    body = ddl.split("(", 1)[1]
    return [
        m.group(1)
        for line in body.splitlines()
        if (m := re.match(r"\s+([a-z0-9_]+) ", line))
        and m.group(1) not in {"UNIQUE", "INDEX", "CONSTRAINT"}
    ]


def test_v2_trigger_compares_every_revision_column_but_the_link():
    assert list(mr.REVISION_COLUMNS) == _facts_columns()
    body = next(t.ddl for t in mr.TRIGGERS if t.name == mr.NEW_TRIGGER)
    for col in mr.REVISION_COLUMNS:
        if col != mr.LINK:
            assert f"OLD.{col} <=> NEW.{col}" in body, col
    assert f"OLD.{mr.LINK} <=> NEW.{mr.LINK}" in body  # an unchanged link refused
    assert f"x.from_revision_id = OLD.{mr.LINK}" in body  # needs its ledger row
    assert f"x.to_revision_id <=> NEW.{mr.LINK}" in body
    assert mr.UPDATE_REFUSED in body


def test_link_is_not_part_of_the_revision_content_hash():
    """A re-pointed revision keeps its ``content_sha256`` (#1649 verifier)."""
    row = ap.ActivityRevisionRow(
        lineage_key="snaptrade:b:a:k",
        activity_class="buy",
        trade_date=date(2026, 11, 2),
        original_type="BUY",
        currency="USD",
        valid_as_of=datetime(2026, 11, 2, tzinfo=timezone.utc),
    )
    other = ap.ActivityRevisionRow(
        **{**row.__dict__, "supersedes_content_sha256": "a" * 64}
    )
    assert row.content_sha256 == other.content_sha256


def test_new_guard_exists_before_the_old_one_is_dropped():
    names = [t.name for t in mr.MIGRATION.tables]
    assert names.index(mr.NEW_TRIGGER) < names.index(f"drop {mr.OLD_TRIGGER}")
    drop = next(t for t in mr.MIGRATION.tables if t.ddl.startswith("DROP"))
    assert drop.ddl == f"DROP TRIGGER IF EXISTS {mr.OLD_TRIGGER}" and drop.guard is None
    assert mf.immutable_trigger(mr.REVISIONS).name == mr.OLD_TRIGGER
    assert mr.MIGRATION.requires == ((mh.MIGRATION_NAME, mh.MIGRATION_VERSION),)


def test_repoint_ledger_is_append_only_ids_only_and_has_no_fk_to_revisions():
    (ddl,) = (t.ddl for t in mr.TABLES)
    assert "REFERENCES activity_revisions" not in ddl
    assert "REFERENCES activities" not in ddl
    for value in ("amount", "price", "units", "content_sha256", "description"):
        assert value not in ddl
    trig = {t.name: t.ddl for t in mr.TRIGGERS}
    for event in ("UPDATE", "DELETE"):
        assert "append-only" in trig[f"trg_{mr.REPOINTS}_b{event[0].lower()}"]
    bi = trig[f"trg_{mr.REPOINTS}_bi"]
    assert "WITH RECURSIVE" in bi and "p.nxt <=> NEW.to_revision_id" in bi
    assert "'snaptrade'" in bi  # only SnapTrade-derived revisions are skipped


def test_eraser_grants_are_column_scoped_keys_only():
    text = mr.table_grants_sql()
    assert "DELETE" not in text and "LOCK TABLES" not in text
    assert "GRANT OPTION" not in text and "*.*" not in text
    assert re.search(r"ON \w+\.\* ", text) is None
    eraser = [ln for ln in text.splitlines() if f"TO '{mr.ROLE}'" in ln]
    assert eraser == [
        f"GRANT SELECT (supersedes_revision_id, revision_no), UPDATE "
        f"(supersedes_revision_id) ON {mr.DB}.activity_revisions TO '{mr.ROLE}';",
        f"GRANT INSERT ON {mr.DB}.{mr.REPOINTS} TO '{mr.ROLE}';",
    ]


def test_every_trigger_read_is_granted_to_the_definer():
    cols = mr.MIGRATOR_GUARD_COLUMNS
    for t in mr.TRIGGERS:
        m = re.search(r" ON (\w+) FOR EACH ROW", t.ddl)
        if m is None:
            continue  # the DROP
        for col in re.findall(r"(?:OLD|NEW)\.([a-z0-9_]+)", t.ddl):
            assert col in cols[m.group(1)], (t.name, col)
        for table, alias in re.findall(r"(?:FROM|JOIN) (\w+) (\w)\b", t.ddl):
            for col in re.findall(rf"\b{alias}\.([a-z0-9_]+)", t.ddl):
                if table in cols and col not in {"id", "nxt", "depth"}:
                    assert col in cols[table], (t.name, table, col)


def test_store_records_before_updating_and_deletes_newest_first():
    calls: list[tuple[str, tuple]] = []

    class Cur:
        rowcount = 1

        def execute(self, sql, args=()):
            calls.append((sql, args))

    tomb = type("T", (), {"id": "t1"})()
    n = em.MySqlErasureStore._repoint(  # pylint: disable=protected-access
        Cur(), tomb, "o1", [("a", "r3", "r2", "r1")], None
    )
    assert n == 1
    assert calls[0][0].startswith("INSERT INTO erasure_revision_repoints")
    assert calls[0][1][1:7] == ("o1", "t1", "a", "r3", "r2", "r1")
    assert calls[1][0].startswith("UPDATE activity_revisions SET supersedes")
    assert calls[1][1] == ("r1", "o1", "r3", "r2")  # compare-and-set on the old
    Cur.rowcount = 0
    with pytest.raises(RuntimeError):
        em.MySqlErasureStore._repoint(  # pylint: disable=protected-access
            Cur(), tomb, "o1", [("a", "r3", "r2", "r1")], None
        )
    calls.clear()
    em.MySqlErasureStore._delete(  # pylint: disable=protected-access
        Cur(), "activity_revisions", "o1", ["r2"]
    )
    assert calls[0][0].endswith("ORDER BY revision_no DESC")


def test_dry_run_never_connects(capsys):
    def boom(_db):
        raise AssertionError("dry run connected")

    assert mr.run([], connect=boom) == 0
    out = capsys.readouterr().out
    assert f"CREATE TABLE IF NOT EXISTS {mr.REPOINTS}" in out
    assert f"DROP TRIGGER IF EXISTS {mr.OLD_TRIGGER};" in out

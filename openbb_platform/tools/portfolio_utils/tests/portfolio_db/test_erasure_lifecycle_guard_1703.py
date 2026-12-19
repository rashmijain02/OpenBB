"""#1703 / #1704 erasure and lifecycle hardening, offline.

* #1703 (1): the re-point ledger's ``BEFORE INSERT`` guard (v2) also refuses a
  walk that skips any activity's ``effective_revision_id``.
* #1704 (1): a lifecycle row goes only by the ``ON DELETE CASCADE`` of its
  revision FK (one atomic ``ALTER TABLE``); the lifecycle guard (v2) refuses
  every direct delete (cascades fire no trigger), so ``pdp_eraser`` cannot
  delete a lifecycle row and keep its revision, and a revision delete that
  fails (1451, also under ``DELETE IGNORE``) keeps its lifecycle row (review
  F1). The eraser counts the rows it locks before the revision deletes.
* #1704 (2): a stored zero hashes as ``0`` or ``-0`` (one shared helper for
  the lifecycle backfill and the #1649 rebuild verifier).
* #1704 (3): the mirror branch of ``MySqlErasureStore._delete`` honours
  ``DELETE_KEYS``.

The MySQL behaviour is in ``test_erasure_lifecycle_guard_live_1703.py``. All
data is synthetic.
"""

# pylint: disable=protected-access
# ruff: noqa: S101,S608,D103

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from portfolio_utils.portfolio_db import (
    erasure_mysql as em,
    migrate_activity_lifecycle as mal,
    migrate_activity_supersession as mas,
    migrate_erasure_lifecycle_guard as mlg,
    migrate_erasure_repoint as mr,
)
from portfolio_utils.portfolio_db.publish import activities as ap
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState


def _ddl(name: str) -> str:
    return next(t.ddl for t in mlg.MIGRATION.tables if t.name == name)


def _names() -> list[str]:
    return [t.name for t in mlg.MIGRATION.tables]


# ---- #1703 (1): a skipped revision is never an effective one ----------------------


def test_repoint_insert_guard_v2_refuses_skipping_an_effective_revision():
    bi = _ddl(mlg.REPOINT_BI_V2)
    assert bi.startswith(
        f"CREATE TRIGGER {mlg.REPOINT_BI_V2} BEFORE INSERT ON {mr.REPOINTS}"
    )
    assert (
        "JOIN activities a ON a.effective_revision_id = p.id "
        "AND a.owner_id = NEW.owner_id" in bi
    )
    assert mlg.EFFECTIVE_SKIPPED in bi
    # every check of the v1 guard is kept
    v1 = next(t.ddl for t in mr.TRIGGERS if t.name == mlg.REPOINT_BI_V1)
    v1_body = v1.split("BEGIN\n", 1)[1].rsplit("\nEND", 1)[0]
    assert v1_body in bi


def test_v2_guards_exist_before_the_v1_guards_are_dropped():
    names = _names()
    for new, old in (
        (mlg.REPOINT_BI_V2, mlg.REPOINT_BI_V1),
        (mlg.LIFECYCLE_BD_V2, mlg.LIFECYCLE_BD_V1),
    ):
        assert names.index(new) < names.index(f"drop {old}")
        drop = _ddl(f"drop {old}")
        assert drop == f"DROP TRIGGER IF EXISTS {old}"
    assert mlg.LIFECYCLE_BD_V1 in {t.name for t in mal.TABLES}
    assert mlg.MIGRATION.requires == ((mal.MIGRATION_NAME, mal.MIGRATION_VERSION),)


# ---- #1704 (1): a lifecycle row goes only with its revision -------------------------


def test_lifecycle_fk_becomes_cascade_in_one_guarded_statement():
    alter = next(t for t in mlg.MIGRATION.tables if t.name == mlg.FK_CASCADE)
    assert alter.ddl == (
        f"ALTER TABLE {mal.TABLE} DROP FOREIGN KEY {mlg.FK_RESTRICT}, "
        f"ADD CONSTRAINT {mlg.FK_CASCADE} FOREIGN KEY (owner_id, revision_id) "
        "REFERENCES activity_revisions (owner_id, id) ON DELETE CASCADE"
    )
    assert alter.guard is not None and alter.guard[1] == (mal.TABLE, mlg.FK_CASCADE)
    # the RESTRICT FK it replaces is the one #1683 created
    side = next(t.ddl for t in mal.TABLES if t.name == mal.TABLE)
    assert (
        f"CONSTRAINT {mlg.FK_RESTRICT} FOREIGN KEY (owner_id, revision_id) "
        "REFERENCES activity_revisions (owner_id, id)\n" in side
    )
    # the guard refusing direct deletes exists before the cascade does
    names = _names()
    assert names.index(mlg.LIFECYCLE_BD_V2) < names.index(mlg.FK_CASCADE)


def test_lifecycle_delete_guard_v2_refuses_every_direct_delete():
    guard = _ddl(mlg.LIFECYCLE_BD_V2)
    assert guard == (
        f"CREATE TRIGGER {mlg.LIFECYCLE_BD_V2} BEFORE DELETE ON {mal.TABLE} "
        f"FOR EACH ROW\nBEGIN\n    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = "
        f"'{mlg.LIFECYCLE_REFUSED}';\nEND"
    )


def test_no_trigger_or_record_table_on_the_revision_delete():
    assert mlg.TABLES == ()
    assert all(" ON activity_revisions " not in t.ddl for t in mlg.TRIGGERS)
    assert not hasattr(mlg, "DELETIONS") and not hasattr(mlg, "REVISION_BD")


def test_eraser_loses_its_lifecycle_delete_and_keeps_its_key_select():
    text = mlg.table_grants_sql()
    assert (
        f"REVOKE IF EXISTS DELETE ON {mlg.DB}.{mal.TABLE} FROM 'pdp_eraser' "
        "IGNORE UNKNOWN USER;" in text
    )
    assert "SELECT (owner_id, revision_id)" not in text.split("REVOKE")[1]
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert all("pdp_migrator" in g for g in grants)
    assert all("*.*" not in g and "GRANT OPTION" not in g for g in grants)
    # nobody gets DELETE on the lifecycle table: the cascade needs none
    assert not [g for g in grants if "DELETE" in g]


def test_every_trigger_read_is_granted_to_the_definer():
    cols = mlg.MIGRATOR_GUARD_COLUMNS
    granted = mlg.table_grants_sql()
    for table, names in cols.items():
        assert (
            f"GRANT SELECT ({', '.join(names)}) ON {mlg.DB}.{table} TO 'pdp_migrator';"
            in granted
        ), table
    for t in mlg.TRIGGERS:
        m = re.search(r" ON (\w+) FOR EACH ROW", t.ddl)
        assert m is not None
        for col in re.findall(r"(?:OLD|NEW)\.([a-z0-9_]+)", t.ddl):
            assert col in cols.get(m.group(1), ()), (t.name, col)
        for table, alias in re.findall(r"(?:FROM|JOIN) (\w+) (\w)\b", t.ddl):
            for col in re.findall(rf"\b{alias}\.([a-z0-9_]+)", t.ddl):
                if col not in {"nxt", "depth"}:
                    assert col in cols.get(table, ()), (t.name, table, col)


def test_post_backfill_revokes_keep_this_migrations_trigger_columns():
    keep = mal.kept_migrator_columns()
    for table, cols in mlg.MIGRATOR_GUARD_COLUMNS.items():
        assert set(cols) <= keep.get(table, set()), table


def _apply_log(monkeypatch, links=None, generations=()):
    store = em.MySqlErasureStore(connect=lambda _db: None)
    plan = em.Plan(
        canonical={
            "activity_revisions": ["r1", "r2"],
            em.LIFECYCLES: ["r1"],
            "activities": ["a1"],
            "canonical_generations": list(generations),
        },
    )
    links = links or {}
    monkeypatch.setattr(store, "_plan", lambda *_a: plan)

    class Cur:
        def __init__(self):
            self.log: list[tuple[str, tuple]] = []
            self.rowcount = 1

        def execute(self, sql, params=()):
            self.log.append((sql, tuple(params)))

        def fetchone(self):
            return None

        def fetchall(self):
            sql = self.log[-1][0]
            if sql.startswith(f"SELECT revision_id FROM {em.LIFECYCLES}"):
                return [("r1",), ("r2",)]  # what the database holds now
            if sql.startswith(f"SELECT old_activity_id FROM {em.SUPERSESSIONS}"):
                column = sql.split(" IN (")[0].rsplit(" ", 1)[-1]
                ids = set(self.log[-1][1][1:])
                return [(old,) for old, row in links.items() if row[column] in ids]
            return []

    cur = Cur()
    tomb = SimpleNamespace(
        id="t1",
        provider="snaptrade",
        secret_ref_sha256="0" * 64,
        preview_sha256="0" * 64,
        erased_at=datetime(2026, 12, 1),
    )
    counts = store._apply_txn(cur, tomb, "o", "b1")
    return cur.log, counts


def _link(old, new, retiring, generation):
    return {
        "old_activity_id": old,
        "new_activity_id": new,
        "retiring_revision_id": retiring,
        "generation_id": generation,
    }


def test_eraser_counts_cascaded_supersession_links_in_the_tombstone(monkeypatch):
    """#1607 review: the FK cascade takes the links; the tombstone counts them."""
    assert em.SUPERSESSIONS == ap.SUPERSESSION_TABLE
    links = {
        # matched by old, new and retiring revision: counted once
        "a1": _link("a1", "a9", "r2", "g7"),
        # matched only by its new activity / only by its generation
        "a8": _link("a8", "a1", "r8", "g8"),
        "a6": _link("a6", "a5", "r6", "g1"),
        # names nothing erased: kept, not counted
        "a7": _link("a7", "a4", "r7", "g7"),
    }
    log, counts = _apply_log(monkeypatch, links, generations=["g1"])
    assert counts[em.SUPERSESSIONS] == 3
    locks = [
        i
        for i, (s, _) in enumerate(log)
        if s.startswith(f"SELECT old_activity_id FROM {em.SUPERSESSIONS}")
    ]
    assert len(locks) == 4 and all(log[i][0].endswith("FOR SHARE") for i in locks)
    assert all(log[i][1][0] == "o" for i in locks)  # owner-scoped
    revs = [
        i
        for i, (s, _) in enumerate(log)
        if s.startswith("DELETE FROM activity_revisions")
    ]
    # locked after the chain heads and before any cascade source goes
    assert revs and max(locks) < revs[0]
    assert not [s for s, _ in log if s.startswith(f"DELETE FROM {em.SUPERSESSIONS}")]
    # the tombstone records the count, never the ids
    (args,) = [p for s, p in log if s == em.SQL_INSERT_TOMBSTONE]
    erased = json.loads(args[6])
    assert erased[em.SUPERSESSIONS] == 3
    assert not {"a1", "a6", "a8", "a9"} & set(str(v) for v in erased.values())


def test_eraser_records_no_supersession_count_when_none_go(monkeypatch):
    _log, counts = _apply_log(monkeypatch, {"a7": _link("a7", "a4", "r7", "g7")})
    assert em.SUPERSESSIONS not in counts


def test_eraser_gets_only_the_supersession_key_select():
    text = mas.table_grants_sql()
    eraser = [g for g in text.splitlines() if "'pdp_eraser'" in g]
    assert eraser == [
        f"GRANT SELECT (owner_id, old_activity_id, new_activity_id, "
        f"retiring_revision_id, generation_id) ON {mas.DB}.{mas.TABLE} "
        "TO 'pdp_eraser';"
    ]
    assert "'pdp_eraser'" in mas.roles_sql()


def test_eraser_never_deletes_lifecycle_rows_itself(monkeypatch):
    log, counts = _apply_log(monkeypatch)
    assert not [s for s, _ in log if s.startswith(f"DELETE FROM {em.LIFECYCLES}")]
    deletes = [i for i, (s, _) in enumerate(log) if s.startswith("DELETE FROM")]
    revs = [
        i for i in deletes if log[i][0].startswith("DELETE FROM activity_revisions")
    ]
    assert revs
    # the cascade deletes them with their revisions: the count is of the rows
    # locked just before (two in the database), not the plan's one
    locked = [
        i
        for i, (s, p) in enumerate(log)
        if s.startswith(f"SELECT revision_id FROM {em.LIFECYCLES}")
        and s.endswith("FOR SHARE")
    ]
    assert len(locked) == 1 and locked[0] < revs[0]
    assert log[locked[0]][1] == ("o", "r1", "r2")
    assert counts[em.LIFECYCLES] == 2


# ---- #1704 (3): the mirror branch honours DELETE_KEYS ---------------------------


def test_mirror_delete_uses_the_tables_delete_key():
    calls: list[tuple[str, tuple]] = []

    class Cur:
        rowcount = 2

        def execute(self, sql, args=()):
            calls.append((sql, tuple(args)))

    for table in (em.LIFECYCLES, f"`mirror_x`.{em.LIFECYCLES}"):
        calls.clear()
        n = em.MySqlErasureStore._delete(Cur(), table, None, ["r1", "r2"])
        assert n == 2
        assert calls == [
            (f"DELETE FROM {table} WHERE revision_id IN (%s, %s)", ("r1", "r2"))
        ]
    calls.clear()
    em.MySqlErasureStore._delete(Cur(), "`mirror_x`.source_batches", None, ["b"])
    assert calls == [("DELETE FROM `mirror_x`.source_batches WHERE id IN (%s)", ("b",))]


# ---- #1704 (2): signed zero, one helper -------------------------------------------


def test_signed_zero_variants_try_both_signs_of_each_stored_zero():
    zero = Amount(FieldState("value"), Decimal("0E-8"))
    one = Amount(FieldState("value"), Decimal("1.5"))
    absent = Amount(FieldState("absent"))
    got = ap.signed_zero_variants((zero, one, absent, zero))
    assert len(got) == 4
    assert all(g[1] is one and g[2] is absent for g in got)
    signs = {(g[0].value.is_signed(), g[3].value.is_signed()) for g in got}
    assert signs == {(False, False), (False, True), (True, False), (True, True)}
    assert ap.signed_zero_variants((one, absent)) == [(one, absent)]

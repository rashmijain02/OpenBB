"""#1683 (#1653 design I1) activity revision lifecycle, offline.

Migration text (side table, triggers, gate, grants and revokes), the publisher's
lifecycle row, the hash proof of the backfill, the backfill CLI's dry run, and
``plan_chain`` keeping zero-length intervals for ``activities`` chains (A25).
The MySQL behaviour (triggers, grants, values read back) is in
``test_activity_lifecycle_live.py``. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,protected-access
# ruff: noqa: S101,S608,D103

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import replace
from datetime import datetime

import pytest
from portfolio_utils import portfolio_db
from portfolio_utils.portfolio_db import (
    erasure_mysql as em,
    migrate_activity_lifecycle as mal,
    migrate_generation_intervals as mg,
)
from portfolio_utils.portfolio_db.publish import activities as ap

from . import test_activity_publisher as ta
from .activity_fakes import FakeConn

# ---- migration text -----------------------------------------------------------------


def _ddl(name: str) -> str:
    return next(t.ddl for t in mal.TABLES if t.name == name)


def test_side_table_is_owner_scoped_and_insert_only():
    ddl = _ddl(mal.TABLE)
    assert (
        "revision_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY"
        in ddl
    )
    assert (
        "FOREIGN KEY (owner_id, revision_id) REFERENCES activity_revisions (owner_id, id)"
        in ddl
    )
    assert "lifecycle ENUM('active', 'cancelled') NOT NULL" in ddl
    assert "recorded_by ENUM('publisher', 'backfill') NOT NULL" in ddl
    update = _ddl(f"trg_{mal.TABLE}_bu")
    assert "BEFORE UPDATE" in update and "IF" not in update  # refuses every update
    # activity_revisions keeps its own immutability trigger: nothing is swapped
    assert not any("activity_revisions_bu" in t.name for t in mal.TABLES)
    assert not any(t.ddl.startswith("DROP") for t in mal.TABLES)


def test_insert_trigger_checks_head_effective_status_and_gate():
    body = _ddl(f"trg_{mal.TABLE}_bi")
    assert "g.resource = 'activities'" in body  # published activity revision
    assert "h.generation_no > g.generation_no" in body  # (1) chain head
    assert "a.effective_revision_id = NEW.revision_id" in body  # (2) effective
    assert (
        "a.status = CASE NEW.lifecycle WHEN 'cancelled' THEN 'rejected' "
        "ELSE 'effective' END" in body
    )  # (3) status mapping
    assert "r.supersedes_revision_id IS NULL" in body
    assert f"EXISTS (SELECT 1 FROM {mal.CLOSED_TABLE})" in body
    assert "connection_id = CONNECTION_ID() AND closed_at IS NULL" in body
    # every check reads only TRIGGER_COLUMNS (granted to the definer)
    for table, cols in mal.TRIGGER_COLUMNS.items():
        assert table in body
        assert cols


def test_erasure_guard_reuses_the_snaptrade_revision_rule():
    guard = _ddl(f"trg_{mal.TABLE}_erase_bd")
    assert "BEFORE DELETE" in guard
    assert "WHERE v.id = OLD.revision_id" in guard
    assert "r.source_kind = 'snaptrade' OR s.source_kind = 'snaptrade'" in guard


def test_requires_the_interval_migration():
    assert mal.MIGRATION.requires == ((mg.MIGRATION_NAME, mg.MIGRATION_VERSION),)


def test_grants_are_least_privilege():
    text = mal.table_grants_sql()
    assert f"GRANT INSERT ON openbb_portfolio.{mal.TABLE} TO 'pdp_publisher';" in text
    assert (
        f"GRANT SELECT (owner_id, revision_id), DELETE ON openbb_portfolio.{mal.TABLE}"
        " TO 'pdp_eraser';" in text
    )
    assert f"GRANT SELECT ON openbb_portfolio.{mal.TABLE} TO 'pdp_reader';" in text
    assert (
        "GRANT SELECT (owner_id, erased_at) ON openbb_portfolio.erasure_tombstones "
        "TO 'pdp_reader';" in text
    )
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert not any("erased_counts" in g for g in grants)
    assert all("*.*" not in g and "GRANT OPTION" not in g for g in grants)
    assert [g for g in grants if "DELETE" in g] == [
        g for g in grants if "pdp_eraser" in g
    ]
    # no writer role on the gate tables
    for g in grants:
        if mal.CLOSED_TABLE in g or mal.SESSIONS_TABLE in g:
            assert g.endswith("TO 'pdp_migrator';"), g
    assert not any(
        "UPDATE" in g and "closed_at" not in g for g in grants
    )  # no table UPDATE anywhere


def test_revokes_close_first_and_keep_every_trigger_column():
    text = mal.post_backfill_revokes_sql()
    lines = [ln for ln in text.splitlines() if not ln.startswith("--")]
    assert lines[0] == (
        f"INSERT IGNORE INTO openbb_portfolio.{mal.CLOSED_TABLE} (id) VALUES (1);"
    )
    assert (
        f"REVOKE IF EXISTS INSERT ON openbb_portfolio.{mal.TABLE} FROM 'pdp_migrator';"
        in text
    )
    keep = mal.kept_migrator_columns()
    for table, cols in mal.TRIGGER_COLUMNS.items():
        assert set(cols) <= keep[table]
    revoked: dict[str, set[str]] = {}
    for ln in lines:
        if ln.startswith("REVOKE IF EXISTS SELECT ("):
            head = "REVOKE IF EXISTS SELECT ("
            cols, rest = ln[len(head) :].split(") ON openbb_portfolio.")
            revoked[rest.split()[0]] = {c.strip() for c in cols.split(",")}
    for table, cols in revoked.items():
        assert not cols & keep.get(table, set()), table
    # #1673's trg_activity_revisions_bu_v2 reads every revision column as
    # definer, so none of the hashed revision columns is revoked
    assert "activity_revisions" not in revoked
    assert {"trade_date", "trade_at", "account_id"} <= revoked["activities"]


def _trigger_column_maps() -> dict[str, dict[str, set[str]]]:
    """Every migration's map of the columns its triggers read as definer."""
    maps: dict[str, dict[str, set[str]]] = {}
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if not info.name.startswith("migrate_"):
            continue
        mod = importlib.import_module(f"portfolio_utils.portfolio_db.{info.name}")
        for attr in dir(mod):
            if not (attr.endswith("GUARD_COLUMNS") or attr == "TRIGGER_COLUMNS"):
                continue
            value = getattr(mod, attr)
            if isinstance(value, dict):
                maps[f"{info.name}.{attr}"] = {t: set(c) for t, c in value.items()}
        if hasattr(mod, "TRIGGER_READ_COLUMNS") and hasattr(mod, "TABLE"):
            maps[f"{info.name}.TRIGGER_READ_COLUMNS"] = {
                mod.TABLE: set(mod.TRIGGER_READ_COLUMNS)
            }
    return maps


def test_revokes_never_name_a_column_any_migration_trigger_reads():
    # #1673's trg_activity_revisions_bu_v2 reads every activity_revisions
    # column as pdp_migrator; revoking one breaks every revision UPDATE (1143)
    maps = _trigger_column_maps()
    assert "migrate_erasure_repoint.MIGRATOR_GUARD_COLUMNS" in maps
    assert "migrate_generation_intervals.TRIGGER_COLUMNS" in maps
    head = "REVOKE IF EXISTS SELECT ("
    for ln in mal.post_backfill_revokes_sql().splitlines():
        if not ln.startswith(head):
            continue
        cols, rest = ln[len(head) :].split(") ON openbb_portfolio.")
        table = rest.split()[0]
        named = {c.strip() for c in cols.split(",")}
        for source, read in maps.items():
            assert not named & read.get(table, set()), (source, table)


# ---- pinned versions and the hash proof (A17, offline half) ------------------------


def test_current_publisher_version_is_pinned():
    assert ap.PUBLISHER_VERSION in mal.PINNED_PUBLISHER_VERSIONS


def _stored(r: ap.ActivityRevisionRow, supersedes: str | None = None) -> tuple:
    """One SQL_UNRECORDED row as MySQL would return it (amounts at column scale)."""
    amounts: list = []
    for name in ap.REVISION_AMOUNTS:
        a = getattr(r, name)
        amounts += [a.value, a.state.value]
    return (
        "rev-1",
        r.content_sha256,
        supersedes,
        *r.header(),
        ap._db_ts(r.valid_as_of),
        r.original_type,
        *amounts,
        r.currency,
        r.description,
    )


def test_hash_proves_exactly_one_lifecycle():
    active = ta.row(amount="-1500.25000000")
    assert mal.prove_lifecycle(_stored(active)) == "active"
    cancelled = replace(active, lifecycle="cancelled")
    assert mal.prove_lifecycle(_stored(cancelled, "rev-0")) == "cancelled"
    # #1673: an erasure may re-point a kept cancellation's predecessor to NULL;
    # the hash still proves it
    assert mal.prove_lifecycle(_stored(cancelled)) == "cancelled"


def test_negative_zero_is_proven_from_the_stored_zero():
    """A17 finding: ``Decimal('-0')`` hashes as ``"-0"``; MySQL returns ``0``."""
    r = ta.row(amount="0.00000000", fee=ta.val("-0"))
    stored = list(_stored(r))
    i = 3 + len(mal.HEADER_COLUMNS) + 2
    for k in (4, 6):  # amount, fee as DECIMAL(24,8) reads them back
        stored[i + k] = ta.val("0E-8").value
    assert mal.prove_lifecycle(tuple(stored)) == "active"


def test_tampered_row_is_unprovable():
    stored = list(_stored(ta.row()))
    i = 3 + len(mal.HEADER_COLUMNS) + 2  # first amount value (units)
    stored[i + 4] = ta.val("-1500.26").value  # amount
    assert mal.prove_lifecycle(tuple(stored)) is None


def test_unknown_publisher_version_is_unprovable(monkeypatch):
    stored = _stored(ta.row())
    monkeypatch.setattr(mal, "PINNED_PUBLISHER_VERSIONS", ("another/9",))
    assert mal.prove_lifecycle(stored) is None


def test_publisher_hash_is_the_shared_function():
    r = ta.row()
    assert r.content_sha256 == ap.revision_content_sha256(
        version=ap.PUBLISHER_VERSION,
        header=r.header(),
        valid_as_of=r.valid_as_of,
        original_type=r.original_type,
        amounts=tuple(getattr(r, n) for n in ap.REVISION_AMOUNTS),
        currency=r.currency,
        description=r.description,
        lifecycle=r.lifecycle,
    )


# ---- publisher: one row per new revision, after the pointer move -------------------


def test_publisher_records_each_new_revision_after_the_pointer_move():
    conn = FakeConn()
    conn.seed_epoch(ta.OWNER, 1)
    r1 = ta.row()
    ta.publish(conn, ta.cand([r1, ta.row(ta.KEY_B)]))
    cancel = ta.correction(r1, lifecycle="cancelled")
    ta.publish(conn, ta.cand([cancel], source_ref="b2"))
    back = ta.correction(cancel, lifecycle="active")
    ta.publish(conn, ta.cand([back], source_ref="b3"))
    ta.publish(conn, ta.cand([back], source_ref="b4"))  # unchanged: no new row
    a = ta.activity(conn)
    revs = ta.revisions(conn, a["id"])
    life = conn.committed.lifecycles
    assert [life[r["id"]]["lifecycle"] for r in revs] == [
        "active",
        "cancelled",
        "active",
    ]
    assert len(life) == 4 and {x["recorded_by"] for x in life.values()} == {"publisher"}
    # order inside the transaction: compare-and-set, then the lifecycle row
    log = conn.log
    for i, sql in enumerate(log):
        if sql == ap.SQL_SET_EFFECTIVE:
            assert log[i + 1] == ap.SQL_INSERT_LIFECYCLE
    assert log.count(ap.SQL_INSERT_LIFECYCLE) == 4
    assert "lifecycle" in ap.FAULT_STAGES
    assert ap.FAULT_STAGES.index("status") < ap.FAULT_STAGES.index("lifecycle")


# ---- erasure: lifecycle rows go before their revisions -----------------------------


def test_erasure_deletes_lifecycle_rows_before_revisions(monkeypatch):
    from types import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        SimpleNamespace,
    )

    store = em.MySqlErasureStore(connect=lambda _db: None)
    plan = em.Plan(
        canonical={
            "activity_revisions": ["r1", "r2"],
            em.LIFECYCLES: ["r1"],
            "activities": ["a1"],
        },
    )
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
            return []

    cur = Cur()
    tomb = SimpleNamespace(
        id="t1",
        provider="snaptrade",
        secret_ref_sha256="0" * 64,
        preview_sha256="0" * 64,
        erased_at=datetime(2026, 12, 1),
    )
    store._apply_txn(cur, tomb, "o", "b1")
    sqls = [s for s, _ in cur.log]
    life = sqls.index(
        f"DELETE FROM {em.LIFECYCLES} WHERE owner_id = %s AND revision_id IN (%s)"
    )
    revs = next(
        i for i, s in enumerate(sqls) if s.startswith("DELETE FROM activity_revisions")
    )
    assert life < revs
    assert cur.log[life][1] == ("o", "r1")


# ---- backfill CLI (offline) --------------------------------------------------------


class _BackfillConn:
    """Answers the backfill's reads with ``rows``; records every statement."""

    def __init__(self, rows):
        self.rows = rows
        self.log: list[str] = []
        self.commits = 0

    def cursor(self):
        conn = self

        class Cur:
            def __init__(self):
                self._rows: list = []

            def execute(self, sql, _params=None):
                conn.log.append(sql)
                self._rows = []
                if sql == "SELECT DATABASE()":
                    self._rows = [("openbb_portfolio",)]
                elif sql == mal.SQL_ACCOUNTS:
                    self._rows = [("o", "acc")] if conn.rows else []
                elif sql == mal.SQL_UNRECORDED:
                    self._rows = list(conn.rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        return Cur()

    def begin(self):
        self.log.append("BEGIN")

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.log.append("ROLLBACK")

    def close(self):
        pass


def test_backfill_is_a_dry_run_by_default():
    conn = _BackfillConn([_stored(ta.row())])
    lines: list[str] = []
    assert mal.run(["--backfill"], connect=lambda _db: conn, out=lines.append) == 0
    assert "dry run" in lines[-1] and "active=1" in lines[-1]
    assert mal.SQL_INSERT_BACKFILL not in conn.log
    assert mal.SQL_SESSION_OPEN not in conn.log and conn.commits == 0


def test_backfill_apply_records_proven_rows_inside_a_session():
    conn = _BackfillConn([_stored(ta.row())])
    lines: list[str] = []
    code = mal.run(
        ["--backfill", "--apply", "--yes"], connect=lambda _db: conn, out=lines.append
    )
    assert code == 0, lines
    i = conn.log.index(mal.SQL_SESSION_OPEN)
    assert conn.log[i + 1] == mal.SQL_INSERT_BACKFILL
    assert conn.log[i + 2] == mal.SQL_SESSION_CLOSE
    assert conn.log.index(mal.SQL_LOCK_CHAIN) < i


def test_unprovable_revision_stays_unrecorded_and_fails_the_run():
    tampered = list(_stored(ta.row()))
    tampered[1] = "f" * 64
    conn = _BackfillConn([tuple(tampered)])
    lines: list[str] = []
    code = mal.run(
        ["--backfill", "--apply", "--yes"], connect=lambda _db: conn, out=lines.append
    )
    assert code == 1
    assert "lifecycle_unprovable=1" in lines[0]
    assert lines[1].startswith("lifecycle_unprovable: 1 revision(s)")
    assert mal.SQL_INSERT_BACKFILL not in conn.log
    assert "f" * 64 not in "\n".join(lines)  # counts only


def test_backfill_refuses_another_database():
    lines: list[str] = []
    code = mal.run(
        ["--backfill", "--database", "openbb_fmp_cache_test"],
        connect=lambda _db: pytest.fail("never connects"),
        out=lines.append,
    )
    assert code == 2


# ---- plan_chain keeps zero-length intervals for activities (A25, offline) ----------

T = datetime(2026, 1, 5, 12)


def _gens():
    return [
        mg.GenRow("g1", 1, T, T, False),
        mg.GenRow("g2", 2, T, None, True),  # same published_at as g1
    ]


def test_same_instant_generations_both_get_an_interval_for_activities():
    plan = mg.plan_chain(_gens(), [], [], keep_empty=True)
    assert [(p.generation_id, p.start, p.end) for p in plan] == [
        ("g1", T, T),
        ("g2", T, None),
    ]


def test_snapshot_chains_still_drop_zero_length_intervals():
    plan = mg.plan_chain(_gens(), [], [])
    assert [p.generation_id for p in plan] == ["g2"]


def test_backfill_passes_keep_empty_only_for_activities(monkeypatch):
    seen: list[tuple[str, bool]] = []
    real = mg.plan_chain

    def spy(gens, rollbacks, erasures, first=None, keep_empty=False):
        seen.append((len(gens), keep_empty))
        return real(gens, rollbacks, erasures, first, keep_empty=keep_empty)

    monkeypatch.setattr(mg, "plan_chain", spy)

    class Cur:
        def __init__(self):
            self._rows: list = []

        def execute(self, sql, _p=None):
            self._rows = []
            if sql == mg.SQL_CHAINS:
                self._rows = [("o", "a", "activities"), ("o", "a", "positions")]
            elif sql == mg.SQL_CHAIN_GENERATIONS:
                self._rows = [("g1", 1, T, T, None), ("g2", 2, T, None, 1)]

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class Conn:
        def cursor(self):
            return Cur()

        def begin(self):
            pass

        def rollback(self):
            pass

    counts = mg.backfill(Conn(), apply=False)
    assert seen == [(2, True), (2, False)]
    assert counts["intervals"] == 3  # activities 2, positions 1

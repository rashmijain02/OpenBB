"""#1643: in-force intervals of canonical generations, offline unit tests.

The live behaviour (real triggers, grants, FKs, the reported scenario with
publishes, rollbacks and an erasure restore, and as-of reads) is in
``test_generation_intervals_live.py``.
"""

# ruff: noqa: D103, S101
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import (
    intervals as iv,
    migrate_generation_intervals as mg,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.repository import QUERIES, SqlSession
from portfolio_utils.portfolio_db.read_api.service import ReadService

from . import interval_fakes
from .read_api_fakes import (
    ACCOUNT as R_ACCOUNT,
    NOW,
    OWNER as R_OWNER,
    FakeRepository,
    generation,
    position,
    seeded_store,
)
from .snapshot_fakes import FakeConn
from .test_snapshot_publisher import ACCOUNT, OWNER, T0, cand, pos, publish

D = datetime(2026, 12, 1)


def at(day: int, hour: int = 0) -> datetime:
    return D + timedelta(days=day, hours=hour)


# ---- migration text --------------------------------------------------------------


def _grants() -> str:
    lines: list[str] = []
    assert mg.run(["--emit-grants=tables"], out=lines.append) == 0
    return "\n".join(lines)


def test_grants_are_column_scoped_without_delete_or_lock_tables():
    text = _grants()
    statements = [s for s in text.splitlines() if s.startswith("GRANT")]
    assert statements
    for st in statements:
        assert "DELETE" not in st and "LOCK TABLES" not in st, st
        assert "*.*" not in st and "GRANT OPTION" not in st, st
        # every UPDATE grant is a column grant
        assert not re.search(r"UPDATE ON", st), st
    assert (
        "GRANT UPDATE (in_force_to) ON openbb_portfolio.canonical_generation_intervals"
        " TO 'pdp_publisher';" in text
    )
    assert "GRANT UPDATE (in_force_to, generation_id) ON" in text
    assert "TO 'pdp_eraser';" in text
    assert (
        "GRANT SELECT ON openbb_portfolio.canonical_generation_intervals"
        " TO 'pdp_reader';" in text
    )
    # the reader gets nothing but SELECT on the intervals
    reader = [s for s in statements if "'pdp_reader'" in s]
    assert reader == [
        "GRANT SELECT ON openbb_portfolio.canonical_generation_intervals"
        " TO 'pdp_reader';"
    ]


def test_ddl_invariants_and_triggers():
    table, _ins, upd, dele = mg.TABLES
    assert "UNIQUE KEY uq_canonical_generation_intervals_open" in table.ddl
    assert "in_force_to IS NULL OR in_force_to >= in_force_from" in table.ddl
    assert "FOREIGN KEY (owner_id, generation_id)" in table.ddl
    assert upd.ddl.startswith("CREATE TRIGGER trg_canonical_generation_intervals_bu")
    assert "a closed interval is final" in upd.ddl
    assert "r.source_kind = 'snaptrade'" in upd.ddl  # only SnapTrade is cleared
    assert "BEFORE DELETE" in dele.ddl and "SIGNAL" in dele.ddl
    assert mg.MIGRATION.requires == (("portfolio_pointer_rollback", "1"),)


def test_dry_run_never_connects():
    lines: list[str] = []

    def boom(_db):
        raise AssertionError("dry run connected")

    assert mg.run([], connect=boom, out=lines.append) == 0
    assert any("dry run" in ln for ln in lines)


# ---- backfill plan -------------------------------------------------------------------


def G(gid, no, pub, sup=None, eff=False):
    return mg.GenRow(gid, no, pub, sup, eff)


def test_plan_plain_chain():
    gens = [
        G("g1", 1, at(1), at(2)),
        G("g2", 2, at(2), at(3)),
        G("g3", 3, at(3), eff=True),
    ]
    plan = mg.plan_chain(gens, [], [])
    assert [(p.generation_id, p.start, p.end) for p in plan] == [
        ("g1", at(1), at(2)),
        ("g2", at(2), at(3)),
        ("g3", at(3), None),
    ]


def test_plan_rollback_then_publish():
    # g1 csv, g2 csv, g3 snaptrade; rollback to g1 at day 4; g4 at day 5
    gens = [
        G("g1", 1, at(1), at(5)),
        G("g2", 2, at(2), at(3)),
        G("g3", 3, at(3), at(4)),
        G("g4", 4, at(5), eff=True),
    ]
    plan = mg.plan_chain(gens, [("g1", 1, at(4))], [])
    assert [(p.generation_id, p.start, p.end) for p in plan] == [
        ("g1", at(1), at(2)),
        ("g2", at(2), at(3)),
        ("g3", at(3), at(4)),
        ("g1", at(4), at(5)),
        ("g4", at(5), None),
    ]


def test_plan_erased_successor_and_erasure_restore():
    # g1 csv, g2 csv, rollback to g1 (day 3), g3 snaptrade (day 4, erased on
    # day 6): the erasure restored the NEWEST remaining generation (g2)
    gens = [
        G("g1", 1, at(1), at(4)),
        G("g2", 2, at(2), eff=True),  # restore cleared its superseded_at
    ]
    plan = mg.plan_chain(gens, [("g1", 1, at(3))], [at(0), at(6)])
    assert [(p.generation_id, p.generation_no, p.start, p.end) for p in plan] == [
        ("g1", 1, at(1), at(2)),
        ("g2", 2, at(2), at(3)),
        ("g1", 1, at(3), at(4)),
        (None, None, at(4), at(6)),  # the erased g3
        ("g2", 2, at(6), None),
    ]


def test_plan_all_erased_chain_is_closed_at_the_erasure():
    gens = [G("g1", 1, at(1), at(2))]  # g2 erased, nothing restored
    plan = mg.plan_chain(gens, [], [at(5)])
    assert [(p.generation_id, p.start, p.end) for p in plan] == [
        ("g1", at(1), at(2)),
        (None, at(2), at(5)),
    ]


def test_plan_stops_at_the_first_existing_interval_and_rerun_is_empty():
    gens = [G("g1", 1, at(1), at(3)), G("g2", 2, at(3), eff=True)]
    plan = mg.plan_chain(gens, [], [], first_existing=at(3))
    assert [(p.generation_id, p.start, p.end) for p in plan] == [("g1", at(1), at(3))]
    assert mg.plan_chain(gens, [], [], first_existing=at(1)) == []


# ---- the writer helper ---------------------------------------------------------------


class _Cur:
    def __init__(self, state):
        self.state, self._rows, self.rowcount, self.log = state, [], 0, []

    def execute(self, sql, params=None):
        self.log.append(sql)
        self._rows, self.rowcount = [], 0
        assert interval_fakes.handle(self.state, self, sql, params)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _St:
    def __init__(self):
        self.intervals = []


CHAIN = ("o", "a", "positions")


def test_move_closes_then_opens_and_clamps_a_clock_step_back():
    st = _St()
    cur = _Cur(st)
    iv.move(cur, CHAIN, at(1), "publish", ("g1", 1), RuntimeError)
    used = iv.move(cur, CHAIN, at(0), "publish", ("g2", 2), RuntimeError)
    assert used == at(1)  # never before the open interval's start
    assert [
        (r["generation_id"], r["in_force_from"], r["in_force_to"]) for r in st.intervals
    ] == [
        ("g1", at(1), at(1)),
        ("g2", at(1), None),
    ]


def test_move_without_generation_only_closes():
    st = _St()
    cur = _Cur(st)
    iv.move(cur, CHAIN, at(1), "publish", ("g1", 1), RuntimeError)
    iv.move(cur, CHAIN, at(2), "erasure_restore", None, RuntimeError)
    assert [r["in_force_to"] for r in st.intervals] == [at(2)]


def test_move_after_a_closed_chain_never_opens_before_its_last_end():
    st = _St()
    cur = _Cur(st)
    iv.move(cur, CHAIN, at(1), "publish", ("g1", 1), RuntimeError)
    iv.move(cur, CHAIN, at(3), "erasure_restore", None, RuntimeError)  # all erased
    used = iv.move(cur, CHAIN, at(2), "publish", ("g2", 2), RuntimeError)
    assert used == at(3)  # clock step back: clamped to the chain's last end
    assert [(r["in_force_from"], r["in_force_to"]) for r in st.intervals] == [
        (at(1), at(3)),
        (at(3), None),
    ]


def test_move_refuses_an_unknown_opener():
    with pytest.raises(RuntimeError, match="interval_opened_by"):
        iv.move(_Cur(_St()), CHAIN, at(1), "manual", ("g1", 1), RuntimeError)


# ---- publisher writes the history (fake store) -------------------------------------


@pytest.fixture
def conn() -> FakeConn:
    c = FakeConn()
    c.seed_epoch(OWNER, 1)
    return c


def test_each_publish_closes_the_previous_interval_at_its_instant(conn):
    t1 = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
    r1 = publish(conn, cand(), now=lambda: t1)
    r2 = publish(
        conn,
        cand(positions=(pos(units="11"),), as_of=T0 + timedelta(days=1)),
        now=lambda: t2,
    )
    n1, n2 = t1.replace(tzinfo=None), t2.replace(tzinfo=None)
    assert interval_fakes.history(conn.committed, ACCOUNT, "positions") == [
        (r1.generation_id, n1, n2, "publish"),
        (r2.generation_id, n2, None, "publish"),
    ]


def test_archived_older_candidate_writes_no_interval(conn):
    publish(conn, cand(as_of=T0 + timedelta(days=2)))
    r = publish(conn, cand(positions=(pos(units="3"),), as_of=T0))
    assert r.outcome == sp.OUTCOME_ARCHIVED
    assert len(conn.committed.intervals) == 1


def test_failed_publish_leaves_no_interval(conn):
    def fault(stage):
        if stage == "lineage":
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        publish(conn, cand(), fault=fault)
    assert conn.committed.intervals == []


# ---- read API --------------------------------------------------------------------------


def test_as_of_sql_reads_the_intervals_with_matching_parameters():
    sql = QUERIES["generation_as_of"]
    assert "FROM canonical_generation_intervals i" in sql
    assert "superseded_at >" not in sql  # never the reopened window

    class Cur:
        description = None

        def execute(self, q, args):
            assert q.count("%s") == len(args)
            self.args = args

        def fetchall(self):
            return []

    cur = Cur()
    assert SqlSession(cur).generation("o", "a", "positions", at(3)) is None
    assert cur.args[-2:] == (at(3), at(3))


class _ErasedSession:
    def __init__(self, inner, erased):
        self._inner, self._erased = inner, erased

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def generation(self, owner_id, account_id, resource, as_of):
        if as_of is not None and self._erased:
            return {"id": None, "generation_no": None, "erased_generation": True}
        return self._inner.generation(owner_id, account_id, resource, as_of)


class _ErasedRepo(FakeRepository):
    erased = True

    def session(self):  # type: ignore[override]
        outer = self

        class _Ctx:
            def __enter__(self):
                self._cm = FakeRepository.session(outer)
                return _ErasedSession(self._cm.__enter__(), outer.erased)

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        return _Ctx()


def test_erased_generation_in_force_is_miss_with_warning_never_another():
    store = seeded_store()
    svc = ReadService(_ErasedRepo(store), clock=lambda: NOW)
    when = datetime(2026, 12, 12, tzinfo=timezone.utc)
    env = svc.read_resource(R_OWNER, R_ACCOUNT, "positions", as_of=when)
    assert env["cache_state"] == "miss" and env["data"] is None
    assert env["meta"]["generation"] is None and env["meta"]["coverage"] is None
    assert [w["code"] for w in env["warnings"]] == ["generation_erased"]


def test_erased_generation_mid_pagination_is_generation_changed():
    store = seeded_store()
    g1 = generation(1, published_at=datetime(2026, 12, 10))
    store.history[(R_OWNER, R_ACCOUNT, "positions")] = [g1]
    store.positions[(R_OWNER, g1["snapshot_id"])] = [position(i) for i in range(3)]
    repo = _ErasedRepo(store)
    repo.erased = False
    svc = ReadService(repo, clock=lambda: NOW)
    when = datetime(2026, 12, 12, tzinfo=timezone.utc)
    first = svc.read_resource(R_OWNER, R_ACCOUNT, "positions", as_of=when, limit=1)
    cursor = first["pagination"]["next_cursor"]
    assert cursor
    repo.erased = True
    with pytest.raises(errors.GenerationChanged):
        svc.read_resource(
            R_OWNER, R_ACCOUNT, "positions", as_of=when, limit=1, cursor=cursor
        )


def test_generation_meta_carries_the_interval():
    store = seeded_store()
    g1 = generation(
        1,
        published_at=datetime(2026, 12, 10),
        in_force_from=datetime(2026, 12, 10),
        in_force_to=datetime(2026, 12, 14),
    )
    store.history[(R_OWNER, R_ACCOUNT, "positions")] = [g1]
    store.positions[(R_OWNER, g1["snapshot_id"])] = [position(1)]
    svc = ReadService(FakeRepository(store), clock=lambda: NOW)
    env = svc.read_resource(
        R_OWNER,
        R_ACCOUNT,
        "positions",
        as_of=datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    meta = env["meta"]["generation"]
    assert (meta["in_force_from"], meta["in_force_to"]) == (
        "2026-12-10T00:00:00Z",
        "2026-12-14T00:00:00Z",
    )
    assert uuid.UUID(meta["id"])


# ---- review fixes: INSERT guard, post-backfill revoke, activities, erasure locks ----


def test_insert_trigger_guards_writers_and_the_backfill():
    ins = next(t for t in mg.TABLES if t.name.endswith("_bi"))
    assert "BEFORE INSERT ON canonical_generation_intervals" in ins.ddl
    assert "NEW.opened_by <> 'backfill'" in ins.ddl
    assert "MAX(COALESCE(in_force_to, in_force_from))" in ins.ddl
    assert "NEW.in_force_to > first_from" in ins.ddl
    assert ins.ddl.count("SIGNAL") == 3


def _revokes() -> list[str]:
    lines: list[str] = []
    assert mg.run(["--emit-revokes"], out=lines.append) == 0
    return [s for s in "\n".join(lines).splitlines() if s.startswith("REVOKE")]


def _migrator_column_grants_elsewhere() -> dict[str, set[str]]:
    """Column SELECTs every other migration grants pdp_migrator (both phases)."""
    import importlib  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    import pkgutil  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    from portfolio_utils import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        portfolio_db,
    )
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        _migrate,
    )

    found: dict[str, set[str]] = {}
    pat = re.compile(
        r"GRANT SELECT \(([^)]*)\) ON openbb_portfolio\.(\w+) TO 'pdp_migrator'"
    )
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if (
            not info.name.startswith("migrate_")
            or info.name == mg.__name__.rsplit(".", 1)[-1]
        ):
            continue
        mod = importlib.import_module(f"portfolio_utils.portfolio_db.{info.name}")
        mig = getattr(mod, "MIGRATION", None)
        if not isinstance(mig, _migrate.Migration):
            continue
        for phase in ("roles", "tables"):
            lines: list[str] = []
            _migrate.run_migration(mig, [f"--emit-grants={phase}"], out=lines.append)
            for cols, table in pat.findall("\n".join(lines)):
                found.setdefault(table, set()).update(
                    c.strip() for c in cols.split(",")
                )
    return found


def test_post_backfill_revoke_text_is_exact_and_keeps_other_definers_columns():
    revokes = _revokes()
    assert revokes[0] == (
        "REVOKE INSERT ON openbb_portfolio.canonical_generation_intervals FROM 'pdp_migrator';"
    )
    # SELECT on the interval table stays (the INSERT trigger reads it)
    assert not any("SELECT ON" in r for r in revokes)
    elsewhere = _migrator_column_grants_elsewhere()
    assert "id" in elsewhere["canonical_generations"]  # the erasure guards
    revoked: dict[str, set[str]] = {}
    for r in revokes[1:]:
        m = re.match(r"REVOKE SELECT \(([^)]*)\) ON openbb_portfolio\.(\w+) FROM", r)
        assert m, r
        revoked[m.group(2)] = {c.strip() for c in m.group(1).split(",")}
    assert set(revoked) == set(mg.BACKFILL_COLUMNS)
    for table, cols in revoked.items():
        # only backfill columns, never one another migration's trigger reads
        assert cols <= set(mg.BACKFILL_COLUMNS[table]), table
        assert not cols & elsewhere.get(table, set()), (table, cols)
        # and every backfill column not needed elsewhere is revoked
        assert cols == set(mg.BACKFILL_COLUMNS[table]) - elsewhere.get(table, set())


def test_activities_publish_keeps_one_open_interval_per_checkpoint_chain():
    from portfolio_utils.portfolio_db.publish import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        activities as ap,
    )

    from . import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        test_activity_publisher as ta,
    )
    from .activity_fakes import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        FakeConn as ActivityConn,
    )

    conn = ActivityConn()
    conn.seed_epoch(ta.OWNER, 1)
    r1 = ta.row()
    first = ta.publish(conn, ta.cand([r1]))
    r2 = ta.correction(r1, amount=ta.val("-1500.30"))
    second = ta.publish(conn, ta.cand([r2], source_ref="batch:0002"))
    gens = conn.committed.generations
    t1 = gens[first.generation_id]["published_at"]
    t2 = gens[second.generation_id]["published_at"]
    hist = interval_fakes.history(conn.committed, ta.ACCOUNT, ap.RESOURCE)
    assert hist == [
        (first.generation_id, t1, t2, "publish"),
        (second.generation_id, t2, None, "publish"),
    ]
    rows = [r for r in conn.committed.intervals if r["resource"] == ap.RESOURCE]
    assert [r["generation_no"] for r in rows] == [
        gens[first.generation_id]["generation_no"],
        gens[second.generation_id]["generation_no"],
    ]
    assert [r["in_force_to"] is None for r in rows].count(True) == 1


class _RecCur:
    """Records SQL; every read is empty (an erasure of nothing but its plan)."""

    def __init__(self):
        self.log: list[tuple[str, tuple]] = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        self.log.append((sql, tuple(params or ())))
        self.rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def test_erasure_locks_chain_heads_before_interval_rows(monkeypatch):
    from types import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        SimpleNamespace,
    )

    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        erasure_mysql as em,
    )

    store = em.MySqlErasureStore(connect=lambda _db: None)
    plan = em.Plan(
        canonical={"canonical_generations": ["g2", "g1"]},
        chains={("acc-b", "positions"), ("acc-a", "activities")},
    )
    monkeypatch.setattr(store, "_plan", lambda *_a: plan)
    cur = _RecCur()
    tomb = SimpleNamespace(
        id="t1",
        provider="snaptrade",
        secret_ref_sha256="0" * 64,
        preview_sha256="0" * 64,
        erased_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    store._apply_txn(cur, tomb, "o", "b1")  # pylint: disable=protected-access
    sqls = [s for s, _p in cur.log]
    heads = [i for i, s in enumerate(sqls) if s == em.SQL_LOCK_CHAIN_HEAD]
    assert [cur.log[i][1] for i in heads] == [
        ("o", "acc-a", "activities"),
        ("o", "acc-b", "positions"),
    ]  # every affected chain, sorted
    first_interval = min(i for i, s in enumerate(sqls) if iv.TABLE in s)
    gen_delete = next(
        i for i, s in enumerate(sqls) if s.startswith("DELETE FROM canonical_gen")
    )
    assert max(heads) < first_interval < gen_delete
    # the head lock is the publishers' row: newest generation of the chain
    assert "ORDER BY generation_no DESC LIMIT 1 FOR UPDATE" in em.SQL_LOCK_CHAIN_HEAD
    assert sp.SQL_LOCK_CHAIN.endswith("ORDER BY generation_no DESC LIMIT 1 FOR UPDATE")

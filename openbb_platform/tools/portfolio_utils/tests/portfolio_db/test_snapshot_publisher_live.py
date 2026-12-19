"""Opt-in live test: FS-028 snapshot publisher and compat views on MySQL 8.4 (#1569).

Runs the real migrations (core, facts, publication as ``pdp_migrator``; the compat
views as the admin account, see the G2 note in ``migrate_compat``) on a THROWAWAY
server, then publishes as a user holding only ``pdp_publisher`` and reads the
compat views as a user holding only ``pdp_reader``. Gated and guarded exactly like
``test_ddl_live_smoke.py`` (same ``PDP_DDL_SMOKE_*`` settings, loopback only, never
port 3306, unique scratch schemas dropped afterwards)::

    docker run -d --rm --name pdp-smoke -p 127.0.0.1:34009:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34009' pytest -m integration \
        tests/portfolio_db/test_snapshot_publisher_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pymysql
import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_auto_decision_guard,
    migrate_compat,
    migrate_connector_guards,
    migrate_decision_immutability,
    migrate_hold_release,
    migrate_owner_decisions,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .test_ddl_live_smoke import (
    Schemas,
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _owner,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)


def val(x: str) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)


@dataclasses.dataclass
class World:
    s: Schemas
    owner: str
    account: str
    inst: list[str]
    pub: tuple[str, str]
    reader: tuple[str, str]
    binding: str = ""

    def admin(self):
        return self.s.admin(self.s.core_db)

    def publisher(self):
        conn = _connect(self.s.cfg, self.s.core_db, *self.pub)
        conn.autocommit(False)
        return conn

    def reader_conn(self):
        return _connect(self.s.cfg, self.s.core_db, *self.reader)

    def approve(self, c: sp.SnapshotCandidate, epoch: int = 1) -> str:
        did = _uid()
        _exec(
            self.admin(),
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, discrepancy_class, outcome, decided_by,"
            " decided_at, policy_epoch, owner_review_sha256) VALUES"
            " (%s,%s,%s,'csv_import','none','accepted','owner',NOW(6),%s,%s)",
            # the owner reviewed this exact candidate (#1626)
            (did, self.owner, c.candidate_ref, epoch, c.candidate_sha256),
        )
        return did

    def publish(self, c: sp.SnapshotCandidate, **kw) -> sp.PublishResult:
        conn = self.publisher()
        try:
            kw.setdefault("approval_ref", self.approve(c, c.policy_epoch))
            return sp.publish_snapshot(conn, c, database=self.s.core_db, **kw)
        finally:
            conn.close()

    def link(self, account: str, kind: str = "snaptrade") -> str:
        """Open an included source link (#1630 fence) for one of the owner's accounts."""
        lid = _uid()
        _exec(
            self.admin(),
            "INSERT INTO account_source_links (id, owner_id, account_id,"
            " source_kind, binding_id, source_key, link_state, effective_from,"
            " active_marker) VALUES (%s,%s,%s,%s,%s,%s,'included',NOW(6),1)",
            (
                lid,
                self.owner,
                account,
                kind,
                self.binding if kind == "snaptrade" else None,
                f"{kind}:{lid}",
            ),
        )
        return lid

    def count(self, table: str) -> int:
        return int(_exec(self.admin(), f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def effective(self, resource: str = "positions") -> list[tuple]:
        return _exec(
            self.admin(),
            "SELECT id, generation_no, snapshot_id FROM canonical_generations"
            " WHERE account_id=%s AND resource=%s AND effective_marker=1",
            (self.account, resource),
        ).fetchall()


def _apply_guards(applied: Schemas, admin) -> None:
    """#1630 connector guards: phase 1, --apply twice as pdp_migrator, phase 2."""

    def scoped(phase: str) -> list[str]:
        lines: list[str] = []
        assert (
            migrate_connector_guards.run([f"--emit-grants={phase}"], out=lines.append)
            == 0
        )
        return _scoped(
            "\n".join(lines), applied.tag, "openbb_portfolio", applied.core_db
        )

    for stmt in scoped("roles"):
        _exec(admin, stmt)
    scratch = dataclasses.replace(
        migrate_connector_guards.MIGRATION, database=applied.core_db
    )

    def connect(_db: str):
        conn = _connect(applied.cfg, applied.core_db, *applied.migrator)
        conn.autocommit(False)
        return conn

    for _ in range(2):  # the second run is a no-op (guard, version row)
        assert (
            _migrate.run_migration(
                scratch, ["--apply", "--yes"], connect=connect, out=lambda _s: None
            )
            == 0
        )
    for stmt in scoped("tables"):
        _exec(admin, stmt)


def _apply_decision_rules(applied: Schemas, admin) -> None:
    """#1571 owner review column and triggers, #1626 no-DELETE trigger, #1645 guard,
    #1626 owner hold release (``released`` outcome and its trigger).

    The publishers read ``owner_review_sha256`` (#1626), so every publisher
    world carries it; each runs as ``pdp_migrator``, twice (no-op re-run).
    #1645 (an ``auto_policy`` row needs the reconciler's ``tolerance``) has its
    definer grant in phase 1, applied before its ``--apply``.
    """

    def scoped(phase: str, module=migrate_owner_decisions) -> list[str]:
        lines: list[str] = []
        assert module.run([f"--emit-grants={phase}"], out=lines.append) == 0
        return _scoped(
            "\n".join(lines), applied.tag, "openbb_portfolio", applied.core_db
        )

    def connect(_db: str):
        conn = _connect(applied.cfg, applied.core_db, *applied.migrator)
        conn.autocommit(False)
        return conn

    for stmt in scoped("roles"):
        _exec(admin, stmt)
    for migration in (
        migrate_owner_decisions.MIGRATION,
        migrate_decision_immutability.MIGRATION,
        migrate_auto_decision_guard.MIGRATION,
        migrate_hold_release.MIGRATION,
    ):
        for module in (migrate_auto_decision_guard, migrate_hold_release):
            if migration is module.MIGRATION:
                for stmt in scoped("roles", module):
                    _exec(admin, stmt)
        scratch = dataclasses.replace(migration, database=applied.core_db)
        for _ in range(2):
            assert (
                _migrate.run_migration(
                    scratch, ["--apply", "--yes"], connect=connect, out=lambda _s: None
                )
                == 0
            )
        if migration is migrate_owner_decisions.MIGRATION:
            for stmt in scoped("tables"):
                _exec(admin, stmt)


@pytest.fixture
def world(applied: Schemas) -> Iterator[World]:
    admin = applied.admin(applied.core_db)
    tag = applied.tag
    definer = f"'{tag}_pdp_view_definer'@'localhost'"

    def scoped(phase: str) -> list[str]:
        lines: list[str] = []
        assert migrate_compat.run([f"--emit-grants={phase}"], out=lines.append) == 0
        return _scoped("\n".join(lines), tag, "openbb_portfolio", applied.core_db)

    # Owner sequence: phase 1 (locked definer, creator role, column grants) as
    # admin; --apply as a short-lived user holding only pdp_view_creator; phase 2.
    for stmt in scoped("roles"):
        _exec(admin, stmt)
    creator = _user_for(admin, applied.cfg, tag, "view_creator")
    applied.users.append(creator[0])
    views = tuple(
        _migrate.Table(
            t.name,
            t.ddl.replace("'pdp_view_definer'", f"'{tag}_pdp_view_definer'"),
            t.guard,
        )
        for t in migrate_compat.MIGRATION.tables
    )
    scratch = dataclasses.replace(
        migrate_compat.MIGRATION, database=applied.core_db, tables=views
    )

    def connect(_db: str):
        conn = _connect(applied.cfg, applied.core_db, *creator)
        conn.autocommit(False)
        return conn

    for _ in range(2):  # the second run is a no-op (guards, version row)
        assert (
            _migrate.run_migration(
                scratch, ["--apply", "--yes"], connect=connect, out=lambda _s: None
            )
            == 0
        )
    definers = _exec(
        admin,
        "SELECT DISTINCT DEFINER, SECURITY_TYPE FROM information_schema.VIEWS"
        " WHERE TABLE_SCHEMA=%s",
        (applied.core_db,),
    ).fetchall()
    assert definers == ((f"{tag}_pdp_view_definer@localhost", "DEFINER"),)
    for stmt in scoped("tables"):
        _exec(admin, stmt)
    _apply_guards(applied, admin)
    _apply_decision_rules(applied, admin)
    owner = _owner(admin, applied.core_db, f"o{applied.tag}")
    hh = _household(admin, applied.core_db, owner, "h1")
    account = _account(admin, applied.core_db, owner, hh, "Brokerage ...0001")
    inst = []
    for sym in ("AAA", "BBB", "CCC"):
        iid = _uid()
        _exec(
            admin,
            "INSERT INTO instruments (id, owner_id, kind, primary_symbol, currency)"
            " VALUES (%s,%s,'equity',%s,'USD')",
            (iid, owner, sym),
        )
        inst.append(iid)
    _exec(
        admin,
        "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
        " VALUES (%s, 1, NOW(6), 'consent')",
        (owner,),
    )
    # FS-038 connector fence: a ready SnapTrade binding with an active consent.
    binding = _uid()
    _exec(
        admin,
        "INSERT INTO connector_bindings (id, owner_id, provider, secret_ref, state)"
        " VALUES (%s, %s, 'snaptrade', 'synthetic-key-ref', 'ready')",
        (binding, owner),
    )
    _exec(
        admin,
        "INSERT INTO consent_policies (id, owner_id, provider, policy_version,"
        " mode, approved_resources, approved_at) VALUES (%s, %s, 'snaptrade',"
        " 'v1', 'personal_key_read_only', %s, NOW(6))",
        (_uid(), owner, '["accounts", "positions", "transactions"]'),
    )
    pub = _user_for(admin, applied.cfg, applied.tag, "publisher")
    reader = _user_for(admin, applied.cfg, applied.tag, "reader")
    applied.users += [pub[0], reader[0]]
    w = World(applied, owner, account, inst, pub, reader, binding)
    w.link(account)  # #1630: the account is linked to its SnapTrade source
    try:
        yield w
    finally:
        _exec(admin, f"DROP USER IF EXISTS {definer}")
        _exec(admin, f"DROP ROLE IF EXISTS '{tag}_pdp_view_creator'")
        _exec(admin, f"DROP ROLE IF EXISTS '{tag}_pdp_owner_reviewer'")
        admin.close()


def pos(inst: str, units: str, mv: str, basis=NULL, disc="") -> sp.PositionRow:
    return sp.PositionRow(
        instrument_id=inst,
        position_discriminator=disc,
        currency="USD",
        units=val(units),
        price=NULL,
        market_value=val(mv),
        cost_basis_total=basis,
        cost_basis_per_unit=NULL,
    )


def cand(w: World, rows, as_of=T0, epoch=1, **kw) -> sp.SnapshotCandidate:
    rows = tuple(rows)
    base = {
        "owner_id": w.owner,
        "account_id": w.account,
        "resource": "positions",
        "source_kind": "snaptrade",
        "valid_as_of": as_of,
        "observed_at": as_of + timedelta(minutes=1),
        "completeness": "complete" if rows else "complete_empty",
        "adapter_version": "snaptrade-adapter/1",
        "normalizer_version": "snaptrade-normalize/1",
        "source_ref": "batch:live",
        "policy_epoch": epoch,
        "positions": rows,
    }
    base.update(kw)
    return sp.SnapshotCandidate(**base)


def _view(w: World, view: str) -> list[dict]:
    cur = w.reader_conn().cursor(pymysql.cursors.DictCursor)
    cur.execute(f"SELECT * FROM {view} WHERE owner_id=%s ORDER BY symbol", (w.owner,))
    return list(cur.fetchall())


def test_publish_supersede_empty_out_of_order_and_compat_views(world: World):
    w = world
    a, b, c = w.inst
    r1 = w.publish(
        cand(
            w,
            [
                pos(a, "0.000000000001", "123456789012.12345678", val("100.5")),
                pos(b, "10", "0"),
                pos(b, "2.5", "7", val("5"), disc="lot2"),
            ],
        )
    )
    assert r1.outcome == sp.OUTCOME_PUBLISHED and r1.generation_no == 1
    view = _view(w, "compat_portfolio_positions")
    assert len(view) == 3
    rows = {r["symbol"]: r for r in view if r["position_key"].endswith(":")}
    assert set(rows) == {"AAA", "BBB"}
    # exact decimals, states kept, null never zero, exact gain, exact key
    assert rows["AAA"]["quantity"] == Decimal("0.000000000001")
    assert rows["AAA"]["current_value"] == Decimal("123456789012.12345678")
    assert rows["AAA"]["total_gain_loss"] == Decimal("123456788911.62345678")
    assert rows["BBB"]["current_value"] == Decimal("0")
    assert rows["BBB"]["current_value_state"] == "value"
    assert rows["BBB"]["cost_basis_total"] is None
    assert rows["BBB"]["cost_basis_total_state"] == "null"
    assert rows["BBB"]["total_gain_loss"] is None
    assert rows["AAA"]["position_key"] == f"{r1.snapshot_id}:{a}:"
    assert {r["generation_id"] for r in rows.values()} == {r1.generation_id}
    basket = {r["symbol"]: r for r in _view(w, "compat_portfolio_basket")}
    assert basket["AAA"]["total_quantity"] == Decimal("0.000000000001")
    # one BBB basis is null, one is 5: the total is unknown, never 5
    assert basket["BBB"]["total_cost_basis"] is None
    assert basket["BBB"]["total_quantity"] == Decimal("12.5")
    assert basket["BBB"]["total_current_value"] == Decimal("7")

    # newer generation: pointer flips, views show only it
    r2 = w.publish(cand(w, [pos(c, "5", "50")], as_of=T0 + timedelta(days=1)))
    assert r2.generation_no == 2 and r2.superseded_generation_id == r1.generation_id
    assert [g[0] for g in w.effective()] == [r2.generation_id]
    view = _view(w, "compat_portfolio_positions")
    assert [r["symbol"] for r in view] == ["CCC"]
    assert {r["generation_id"] for r in view} == {r2.generation_id}
    assert [r["symbol"] for r in _view(w, "compat_portfolio_basket")] == ["CCC"]

    # older data is archived evidence; pointer never moves back
    r_old = w.publish(cand(w, [pos(a, "1", "1")], as_of=T0 - timedelta(days=3)))
    assert r_old.outcome == sp.OUTCOME_ARCHIVED and r_old.generation_id is None
    assert [g[0] for g in w.effective()] == [r2.generation_id]

    # replay of the same candidate: no new rows
    before = {t: w.count(t) for t in ("account_snapshots", "ingest_receipts")}
    again = w.publish(cand(w, [pos(c, "5", "50")], as_of=T0 + timedelta(days=1)))
    assert again.outcome == sp.OUTCOME_REPLAYED
    assert again.generation_id == r2.generation_id
    assert {t: w.count(t) for t in before} == before

    # complete empty supersedes old holdings
    r3 = w.publish(cand(w, [], as_of=T0 + timedelta(days=2)))
    assert r3.outcome == sp.OUTCOME_PUBLISHED and r3.row_count == 0
    assert _view(w, "compat_portfolio_positions") == []
    assert _view(w, "compat_portfolio_basket") == []
    assert w.count("canonical_generations") == 3
    assert w.count("privacy_classifications") == w.count("account_snapshots")


@pytest.mark.parametrize("stage", sp.FAULT_STAGES)
def test_crash_at_each_stage_rolls_back_on_innodb(world: World, stage: str):
    w = world
    a, b, _ = w.inst
    r1 = w.publish(cand(w, [pos(a, "1", "10")]))
    c2 = cand(w, [pos(b, "2", "20")], as_of=T0 + timedelta(days=1))
    did = w.approve(c2)
    tables = (
        "account_snapshots",
        "position_snapshots",
        "ingest_receipts",
        "canonical_generations",
        "source_lineage",
        "privacy_classifications",
    )
    before = {t: w.count(t) for t in tables}

    def fault(at: str) -> None:
        if at == stage:
            raise RuntimeError("simulated crash")

    conn = w.publisher()
    with pytest.raises(RuntimeError):
        sp.publish_snapshot(
            conn, c2, approval_ref=did, database=w.s.core_db, fault=fault
        )
    conn.close()
    assert {t: w.count(t) for t in tables} == before
    assert [g[0] for g in w.effective()] == [r1.generation_id]
    r2 = w.publish(c2, approval_ref=did)
    assert r2.outcome == sp.OUTCOME_PUBLISHED and r2.generation_no == 2
    assert w.publish(c2, approval_ref=did).outcome == sp.OUTCOME_REPLAYED
    assert w.count("canonical_generations") == 2


def test_epoch_lock_blocks_a_concurrent_pause_until_commit(world: World):
    w = world
    a = w.inst[0]
    owner_ctl = w.admin()
    _exec(owner_ctl, "SET SESSION innodb_lock_wait_timeout = 1")
    blocked: list[int] = []

    def fault(at: str) -> None:
        if at == "before_commit":
            with pytest.raises(pymysql.MySQLError) as info:
                _exec(
                    owner_ctl,
                    "INSERT INTO policy_epochs (owner_id, epoch, changed_at,"
                    " reason_class) VALUES (%s, 2, NOW(6), 'pause')",
                    (w.owner,),
                )
            blocked.append(info.value.args[0])

    r = w.publish(cand(w, [pos(a, "1", "1")]), fault=fault)
    assert r.outcome == sp.OUTCOME_PUBLISHED
    assert blocked == [1205]  # lock wait timeout: the pause waited for the commit
    _exec(
        owner_ctl,
        "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
        " VALUES (%s, 2, NOW(6), 'pause')",
        (w.owner,),
    )
    stale = cand(w, [pos(a, "2", "2")], as_of=T0 + timedelta(days=1), epoch=1)
    did = w.approve(stale, 1)
    with pytest.raises(sp.PublishRefused) as refused:
        w.publish(stale, approval_ref=did)
    assert refused.value.code == "policy_epoch_changed"
    assert w.count("canonical_generations") == 1


@pytest.mark.parametrize("first", [True, False])
def test_concurrent_publishers_of_one_candidate_publish_once(world: World, first: bool):
    """Two workers race on the same candidate: one publishes, the other replays.

    ``first`` races the very first generation (no chain row to lock: gap locks,
    resolved by deadlock retry or duplicate key); otherwise a chain head exists.
    """
    w = world
    a, b, _ = w.inst
    if not first:
        w.publish(cand(w, [pos(a, "1", "1")], as_of=T0 - timedelta(days=1)))
    c = cand(w, [pos(b, "3", "3")])
    did = w.approve(c)
    other: list[object] = []

    def run_other() -> None:
        try:
            other.append(w.publish(c, approval_ref=did))
        except (
            Exception
        ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            other.append(exc)

    thread = threading.Thread(target=run_other)

    def fault(at: str) -> None:
        if at == "locked" and thread.ident is None:  # once, not on a retry
            thread.start()
            time.sleep(1.0)  # let the other worker reach its lock wait

    mine = w.publish(c, approval_ref=did, fault=fault)
    thread.join(30)
    assert len(other) == 1 and isinstance(other[0], sp.PublishResult), other
    outcomes = sorted([mine.outcome, other[0].outcome])
    assert outcomes == sorted([sp.OUTCOME_PUBLISHED, sp.OUTCOME_REPLAYED])
    assert mine.generation_id == other[0].generation_id
    assert len(w.effective()) == 1
    assert w.count("ingest_receipts") == (1 if first else 2)


def test_publisher_role_cannot_rewrite_or_delete_evidence(world: World):
    w = world
    w.publish(cand(w, [pos(w.inst[0], "1", "1")]))
    conn = w.publisher()
    for sql in (
        "DELETE FROM position_snapshots",
        "DELETE FROM canonical_generations",
        "UPDATE canonical_generations SET generation_no = 9",
        "UPDATE position_snapshots SET units = 0",
        "UPDATE ingest_receipts SET status = 'erased'",
    ):
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(conn, sql)
        assert info.value.args[0] in (1142, 1143, 1644), sql
    conn.rollback()
    conn.close()


def test_views_run_as_locked_definer_for_a_view_only_principal(world: World):
    """A user with SELECT on the two views only (no base tables) reads them."""
    w = world
    w.publish(cand(w, [pos(w.inst[0], "4", "40")]))
    admin = w.admin()
    name, password = f"{w.s.tag}_u_viewonly", _uid().replace("-", "")
    _exec(admin, f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'")
    w.s.users.append(name)
    for view in ("compat_portfolio_positions", "compat_portfolio_basket"):
        _exec(admin, f"GRANT SELECT ON `{w.s.core_db}`.{view} TO '{name}'@'%'")
    conn = _connect(w.s.cfg, w.s.core_db, name, password)
    for view in ("compat_portfolio_positions", "compat_portfolio_basket"):
        rows = _exec(conn, f"SELECT symbol FROM {view} WHERE owner_id=%s", (w.owner,))
        assert [r[0] for r in rows.fetchall()] == ["AAA"]
    with pytest.raises(pymysql.MySQLError) as info:
        _exec(conn, "SELECT units FROM position_snapshots")
    assert info.value.args[0] in (1142, 1143)
    conn.close()

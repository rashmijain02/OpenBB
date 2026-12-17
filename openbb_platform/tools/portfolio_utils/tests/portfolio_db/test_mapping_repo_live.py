"""Opt-in live test: MySQL account-mapping repository on MySQL 8.4 (#1611).

Applies the real migrations (core, facts, publication, mapping) as a user holding
only ``pdp_migrator``, applies the emitted grant text, then runs the SAME
repository contract as the in-memory repository (``mapping_contract.py``) as a
user holding only ``pdp_owner_control`` with only the emitted grants. Gated and
guarded exactly like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*`` settings,
loopback only, never port 3306, unique scratch schemas dropped afterwards)::

    docker run -d --rm --name pdp-maprepo -p 127.0.0.1:34035:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34035' pytest -m integration \
        tests/portfolio_db/test_mapping_repo_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import datetime, timezone

import pymysql
import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    connector_control as cc,
    mapping as m,
    migrate_core,
    migrate_mapping,
)
from portfolio_utils.portfolio_db.connector_control_mysql import MySqlControlRepository
from portfolio_utils.portfolio_db.mapping_mysql import MySqlMappingRepository

from .mapping_contract import (
    T0,
    MappingRepositoryContract,
    World,
    ask,
    decision,
    disc,
    engine,
    item,
    link,
    uid,
)
from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _household,
    _offline,
    _owner,
    _rejected,
    _scoped,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration


@dataclasses.dataclass
class Live:
    s: Schemas
    world: World
    role_user: tuple[str, str]

    def admin(self):
        return self.s.admin(self.s.core_db)

    def as_role(self):
        return _connect(self.s.cfg, self.s.core_db, *self.role_user)


def _mapping_phase(s: Schemas, phase: str) -> list[str]:
    lines: list[str] = []
    assert migrate_mapping.run([f"--emit-grants={phase}"], out=lines.append) == 0
    return _scoped("\n".join(lines), s.tag, migrate_core.DB, s.core_db)


def _apply_mapping(s: Schemas) -> int:
    scratch = dataclasses.replace(migrate_mapping.MIGRATION, database=s.core_db)

    def connect(_db: str):
        conn = _connect(s.cfg, s.core_db, *s.migrator)
        conn.autocommit(False)
        return conn

    return _migrate.run_migration(
        scratch, ["--apply", "--yes"], connect=connect, out=lambda _s: None
    )


def _binding(conn, db: str, owner: str) -> str:
    bid = uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.connector_bindings (id, owner_id, provider, secret_ref)"
        " VALUES (%s, %s, 'snaptrade', %s)",
        (bid, owner, f"secret-ref-{bid[:8]}"),
    )
    return bid


@pytest.fixture
def live(applied: Schemas) -> Iterator[Live]:
    admin = applied.admin(applied.core_db)
    try:
        for stmt in _mapping_phase(applied, "roles"):
            _exec(admin, stmt)
        for _ in range(2):  # the second run is a no-op (version row, guards)
            assert _apply_mapping(applied) == 0
        for stmt in _mapping_phase(applied, "tables"):
            _exec(admin, stmt)
        role_user = _user_for(admin, applied.cfg, applied.tag, "owner_control")
        applied.users.append(role_user[0])
        owners = [_owner(admin, applied.core_db, f"o{i}{applied.tag}") for i in (1, 2)]
        households = [
            _household(admin, applied.core_db, o, f"h{i}") for i, o in enumerate(owners)
        ]
        bindings = [_binding(admin, applied.core_db, o) for o in owners]

        def connect(_db: str):
            conn = _connect(applied.cfg, applied.core_db, *role_user)
            conn.autocommit(False)
            return conn

        repo = MySqlMappingRepository(connect=connect)
        repo.database = applied.core_db  # scratch schema; the check still runs
        world = World(
            repo, owners[0], owners[1], households[0], households[1], *bindings
        )
        yield Live(applied, world, role_user)
    finally:
        admin.close()


@pytest.fixture
def world(live: Live) -> World:
    return live.world


class TestMySqlMappingRepository(MappingRepositoryContract):
    """The MySQL repository honours the same contract, as pdp_owner_control."""


# ---- MySQL-only guarantees ----------------------------------------------------


def _decided(live: Live) -> m.MappingDecision:
    w = live.world
    rec = disc(w, "p1")
    engine(w).discover(w.owner, [rec], now=T0)
    return ask(w, rec.source_key, "include_new")


def test_decisions_are_append_only_for_the_role_and_by_trigger(live: Live):
    d = _decided(live)
    role = live.as_role()
    for sql in (
        "UPDATE account_mapping_decisions SET action = 'exclude' WHERE id = %s",
        "DELETE FROM account_mapping_decisions WHERE id = %s",
        "DELETE FROM reconciliation_decisions WHERE id = %s",
        "DELETE FROM account_source_links WHERE decision_id = %s",
        "DELETE FROM account_review_items WHERE resolved_by_decision_id = %s",
        "UPDATE account_review_items SET source_key = 'x'"
        " WHERE resolved_by_decision_id = %s",
    ):
        _rejected(role, sql, (d.id,), code=(1142, 1143))
    # even an account with UPDATE (admin) cannot rewrite a decision
    msg = _rejected(
        live.admin(),
        "UPDATE account_mapping_decisions SET action = 'exclude' WHERE id = %s",
        (d.id,),
        code=1644,
    )
    assert "never updated" in msg


def test_decision_is_a_reconciliation_row_stamped_with_the_epoch(live: Live):
    w = live.world
    admin = live.admin()
    for epoch in (1, 2, 3):
        _exec(
            admin,
            "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
            " VALUES (%s, %s, NOW(6), 'consent')",
            (w.owner, epoch),
        )
    d = _decided(live)
    row = _exec(
        admin,
        "SELECT owner_id, candidate_ref, compared_source_kind, discrepancy_class,"
        " outcome, decided_by, policy_epoch FROM reconciliation_decisions"
        " WHERE id = %s",
        (d.id,),
    ).fetchone()
    assert row == (
        w.owner,
        d.source_key,
        "snaptrade",
        "account_mapping",
        "accepted",
        "owner",
        3,
    )
    linked = _exec(
        admin,
        "SELECT COUNT(*) FROM account_source_links WHERE decision_id = %s"
        " AND link_state = 'included' AND active_marker = 1",
        (d.id,),
    ).fetchone()[0]
    assert linked == 1


def test_cross_owner_references_are_refused(live: Live):
    w = live.world
    d = _decided(live)
    rec = disc(w, "p9", owner_binding=False)
    w.repo.add_discovery(w.other_owner, rec)
    # another owner's link may not point at this owner's decision or account
    foreign = dataclasses.replace(
        link(w, rec, d), owner_id=w.other_owner, account_id=d.target_account_id
    )
    with pytest.raises(m.MappingError) as info:
        w.repo.add_link(foreign)
    assert info.value.reason == "reference_not_found"
    # a discovery under another owner's binding is refused too
    with pytest.raises(m.MappingError) as info:
        w.repo.add_discovery(w.owner, disc(w, "p8", owner_binding=False))
    assert info.value.reason == "reference_not_found"


def test_panel_epoch_bracket_works_on_one_role(live: Live):
    """#1566's decide route: bump, decide, bump, all as pdp_owner_control."""
    w = live.world
    rec = disc(w, "p1")
    engine(w).discover(w.owner, [rec], now=T0)

    def connect(_db: str):
        conn = _connect(live.s.cfg, live.s.core_db, *live.role_user)
        conn.autocommit(False)
        return conn

    control = MySqlControlRepository(connect=connect, database="openbb_portfolio")
    control.database = live.s.core_db

    def bump() -> int:
        return control.commit_change(
            cc.PolicyChange(
                owner_id=w.owner,
                provider="snaptrade",
                reason_class="mapping_decision",
                at=datetime.now(timezone.utc),
            )
        )

    first = bump()
    d = ask(w, rec.source_key, "exclude")
    second = bump()
    stamped = _exec(
        live.admin(),
        "SELECT policy_epoch, outcome FROM reconciliation_decisions WHERE id = %s",
        (d.id,),
    ).fetchone()
    assert stamped == (first, "rejected")
    assert second == first + 1
    assert control.gate_snapshot(w.owner, "snaptrade").epoch == second
    assert engine(w).link_state(w.owner, rec.source_key) == "excluded"


def test_repository_refuses_a_session_on_another_database(live: Live):
    def connect(_db: str):
        return _connect(live.s.cfg, None)  # admin session with no default schema

    repo = MySqlMappingRepository(connect=connect)
    repo.database = live.s.core_db
    with pytest.raises(_migrate.TargetMismatch):
        repo.list_accounts(live.world.owner)


def _control(live: Live) -> MySqlControlRepository:
    def connect(_db: str):
        conn = _connect(live.s.cfg, live.s.core_db, *live.role_user)
        conn.autocommit(False)
        return conn

    control = MySqlControlRepository(connect=connect, database="openbb_portfolio")
    control.database = live.s.core_db
    return control


def test_control_plane_runs_as_owner_control_with_emitted_grants(live: Live):
    """#1558 commit_change (FOR UPDATE on policy_epochs) and gate_snapshot.

    Covers every column the control plane updates: consent revocation, binding
    state, a lifecycle event and the epoch row. ``record_mapping_change`` (#1566,
    not yet on portfolio) is ``commit_change`` with ``reason_class=
    'mapping_decision'`` and no other change, exercised first.
    """
    w = live.world
    control = _control(live)
    now = datetime.now(timezone.utc)
    first = control.commit_change(
        cc.PolicyChange(w.owner, "snaptrade", "mapping_decision", now)
    )
    consent = cc.ConsentRecord(
        id=uid(),
        owner_id=w.owner,
        provider="snaptrade",
        policy_version="v1",
        approved_resources=("accounts",),
        approved_at=now,
    )
    second = control.commit_change(
        cc.PolicyChange(w.owner, "snaptrade", "consent", now, new_consent=consent)
    )
    third = control.commit_change(
        cc.PolicyChange(
            w.owner,
            "snaptrade",
            "pause",
            now,
            revoke_active_consent=True,
            binding_id=w.binding,
            binding_state="paused",
            lifecycle=cc.LifecycleEvent(
                w.owner, w.binding, "pause", "owner", now, "paused"
            ),
        )
    )
    assert (first, second, third) == (1, 2, 3)
    snap = control.gate_snapshot(w.owner, "snaptrade")
    assert snap.epoch == 3
    assert snap.binding is not None and snap.binding.state == "paused"
    assert snap.consent is None
    assert control.current_epoch(w.owner) == 3


def test_epochs_and_decisions_cannot_be_rewritten(live: Live):
    w = live.world
    _control(live).commit_change(
        cc.PolicyChange(w.owner, "snaptrade", "mapping_decision", T0)
    )
    d = _decided(live)
    role, admin = live.as_role(), live.admin()
    sql = "UPDATE policy_epochs SET changed_at = NOW(6) WHERE owner_id = %s"
    assert "append-only" in _rejected(role, sql, (w.owner,), code=1644)
    assert "append-only" in _rejected(admin, sql, (w.owner,), code=1644)
    for stmt in (
        "UPDATE policy_epochs SET reason_class = 'x' WHERE owner_id = %s",
        "DELETE FROM policy_epochs WHERE owner_id = %s",
    ):
        _rejected(role, stmt, (w.owner,), code=(1142, 1143))
    _rejected(
        role,
        "UPDATE reconciliation_decisions SET outcome = 'rejected' WHERE id = %s",
        (d.id,),
        code=(1142, 1143),
    )
    _rejected(
        role,
        "UPDATE account_source_links SET source_key = 'x' WHERE decision_id = %s",
        (d.id,),
        code=(1142, 1143),
    )


def test_resolved_review_item_cannot_be_reopened_even_by_admin(live: Live):
    d = _decided(live)
    msg = _rejected(
        live.admin(),
        "UPDATE account_review_items SET status = 'open',"
        " resolved_by_decision_id = NULL WHERE resolved_by_decision_id = %s",
        (d.id,),
        code=1644,
    )
    assert "open to resolved" in msg


def test_duplicate_open_review_item_is_refused(live: Live):
    w = live.world
    rec = disc(w, "p1")
    engine(w).discover(w.owner, [rec], now=T0)
    with pytest.raises(m.MappingError) as info:
        w.repo.add_review_item(item(w, rec.source_key))
    assert info.value.reason == "review_item_exists"

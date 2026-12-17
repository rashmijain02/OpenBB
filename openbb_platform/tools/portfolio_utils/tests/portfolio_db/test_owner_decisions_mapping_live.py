"""Opt-in live test: the #1611 mapping repository still works under #1571.

``migrate_owner_decisions`` narrows ``pdp_owner_control`` to a column INSERT on
``reconciliation_decisions`` and adds an owner-row trigger. This module applies
it on top of the mapping fixture of ``test_mapping_repo_live.py`` and runs the
whole mapping repository contract again as ``pdp_owner_control``, then checks
that the same role still cannot write a reviewed (publishable) owner decision.
Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_DSN``,
loopback only, never port 3306, scratch schemas and users dropped afterwards).
All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D101,D103,F401,F811

from __future__ import annotations

from collections.abc import Iterator

import pytest
from portfolio_utils.portfolio_db import (
    migrate_core,
    migrate_owner_decisions as mo,
)

from .mapping_contract import T0, MappingRepositoryContract, World, ask, disc, engine
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _run_portfolio,
    _scoped,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_mapping_repo_live import Live, live

pytestmark = pytest.mark.integration

ER_COLUMNACCESS_DENIED = 1143
ER_SIGNAL = 1644

SQL_OWNER = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
    " policy_epoch) VALUES (UUID(),%s,%s,'snaptrade',%s,'accepted','owner',"
    " NOW(6),0)"
)


def _apply_owner_decisions(live: Live) -> None:
    s = live.s
    admin = live.admin()
    try:

        def scoped(phase: str) -> list[str]:
            lines: list[str] = []
            assert mo.run([f"--emit-grants={phase}"], out=lines.append) == 0
            return _scoped("\n".join(lines), s.tag, migrate_core.DB, s.core_db)

        for stmt in scoped("roles"):
            _exec(admin, stmt)
        assert _run_portfolio(s, mo.MIGRATION) == 0
        for stmt in scoped("tables"):
            _exec(admin, stmt)
    finally:
        admin.close()


@pytest.fixture
def owner_decisions(live: Live) -> Iterator[Live]:
    _apply_owner_decisions(live)
    yield live
    admin = live.admin()
    try:
        _exec(admin, f"DROP ROLE IF EXISTS '{live.s.tag}_pdp_owner_reviewer'")
    finally:
        admin.close()


@pytest.fixture
def world(owner_decisions: Live) -> World:
    return owner_decisions.world


class TestMappingRepositoryUnderOwnerDecisions(MappingRepositoryContract):
    """The #1611 contract, as pdp_owner_control, with #1571 applied."""


def test_mapping_accept_works_and_the_reconciler_is_still_refused(
    owner_decisions: Live,
):
    w = owner_decisions.world
    rec = disc(w, "p1")
    engine(w).discover(w.owner, [rec], now=T0)
    d = ask(w, rec.source_key, "include_new")
    s = owner_decisions.s
    admin = owner_decisions.admin()
    try:
        reconciler = _user_for(admin, s.cfg, s.tag, "reconciler")
    finally:
        admin.close()
    s.users.append(reconciler[0])
    conn = _connect(s.cfg, s.core_db, *reconciler)
    conn.autocommit(True)
    try:
        # an owner row on a publication candidate: no review column, trigger refuses
        _rejected(
            conn, SQL_OWNER, (w.owner, "snapshot:" + "4" * 64, "none"), code=ER_SIGNAL
        )
        _rejected(
            conn,
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, discrepancy_class, outcome, decided_by,"
            " decided_at, policy_epoch, owner_review_sha256) VALUES (UUID(),%s,%s,"
            "'snaptrade','none','accepted','owner',NOW(6),0,%s)",
            (w.owner, "snapshot:" + "4" * 64, "b" * 64),
            code=ER_COLUMNACCESS_DENIED,
        )
    finally:
        conn.close()
    row = _exec(
        owner_decisions.admin(),
        "SELECT candidate_ref, discrepancy_class, decided_by, owner_review_sha256"
        " FROM reconciliation_decisions WHERE id = %s",
        (d.id,),
    ).fetchone()
    assert row == (rec.source_key, "account_mapping", "owner", None)


def test_owner_control_cannot_write_a_reviewed_or_publishable_owner_row(
    owner_decisions: Live,
):
    w = owner_decisions.world
    snap = "snapshot:" + "3" * 64
    role = owner_decisions.as_role()
    role.autocommit(True)
    try:
        # a sync-batch owner decision needs the review column it cannot name
        _rejected(
            role,
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, discrepancy_class, outcome, decided_by,"
            " decided_at, policy_epoch, owner_review_sha256) VALUES (UUID(),%s,%s,"
            "'snaptrade','approval_required','accepted','owner',NOW(6),0,%s)",
            (w.owner, snap, "a" * 64),
            code=ER_COLUMNACCESS_DENIED,
        )
        # without it, the trigger refuses any owner row on a candidate
        _rejected(role, SQL_OWNER, (w.owner, snap, "approval_required"), ER_SIGNAL)
        # and an account_mapping row must name a source account, not a candidate
        _rejected(role, SQL_OWNER, (w.owner, snap, "account_mapping"), ER_SIGNAL)
    finally:
        role.close()
    n = _exec(
        owner_decisions.admin(),
        "SELECT COUNT(*) FROM reconciliation_decisions WHERE candidate_ref = %s",
        (snap,),
    ).fetchone()[0]
    assert n == 0

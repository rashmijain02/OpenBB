"""Opt-in live test: the legacy publisher decision INSERT is revoked (#1670).

Runs on the FS-028 ``world`` (core, facts, publication, owner decisions, all as
``pdp_migrator``) on a THROWAWAY MySQL 8.4. It re-creates a pre-#1606 database
by granting the legacy table-level ``INSERT`` the first ``migrate_publication``
emitted, shows the publisher could then forge an owner or automatic decision,
applies ``migrate_publisher_decision_revoke`` twice and checks the publisher is
refused (1142/1143) while publishing still works. Gated and guarded like
``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only, never port
3306, scratch schemas and users dropped afterwards). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

import dataclasses

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_publisher_decision_revoke as mr,
)

from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _scoped,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_owner_decisions_live import ER_COLUMNACCESS_DENIED, ER_TABLEACCESS_DENIED
from .test_snapshot_publisher_live import World, cand, pos, world

pytestmark = pytest.mark.integration

DENIED = (ER_TABLEACCESS_DENIED, ER_COLUMNACCESS_DENIED)
# an owner row with a review hash: what #1626 binds a publish to
OWNER_ROW = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
    " policy_epoch, owner_review_sha256) VALUES"
    " (%s,%s,%s,'csv_import','none','accepted','owner',NOW(6),1,%s)"
)
# a ``tolerance`` write: what #1645 guards
TOLERANCE_ROW = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
    " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
    " policy_epoch, tolerance) VALUES"
    " (%s,%s,%s,'csv_import','none','deferred','auto_policy',NOW(6),1,'{}')"
)


def _role(w: World) -> str:
    return f"'{w.s.tag}_pdp_publisher'"


def _revoke(w: World) -> None:
    """Owner applies the role-phase text, then ``--apply`` records the version."""
    lines: list[str] = []
    assert mr.run(["--emit-grants=roles"], out=lines.append) == 0
    admin = w.admin()
    try:
        for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
            _exec(admin, stmt)
    finally:
        admin.close()
    scratch = dataclasses.replace(mr.MIGRATION, database=w.s.core_db)

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    out: list[str] = []
    assert (
        _migrate.run_migration(
            scratch, ["--apply", "--yes"], connect=connect, out=out.append
        )
        == 0
    )


def _decision_grants(w: World) -> list[str]:
    rows = _exec(w.admin(), f"SHOW GRANTS FOR {_role(w)}").fetchall()
    return [r[0] for r in rows if "reconciliation_decisions" in r[0]]


def _publisher_insert(w: World, sql: str, args) -> None:
    conn = w.publisher()
    conn.autocommit(True)
    try:
        _exec(conn, sql, args)
    finally:
        conn.close()


def _publisher_refused(w: World, sql: str, args) -> None:
    conn = w.publisher()
    conn.autocommit(True)
    try:
        _rejected(conn, sql, args, DENIED)
    finally:
        conn.close()


def test_legacy_publisher_insert_is_revoked_and_rerun_is_noop(world: World):
    w = world
    c = cand(w, [pos(w.inst[0], "1", "10")])
    # a database provisioned before #1606 (the first migrate_publication text)
    _exec(
        w.admin(),
        f"GRANT INSERT ON {w.s.core_db}.reconciliation_decisions TO {_role(w)}",
    )
    assert any("GRANT SELECT, INSERT ON" in g for g in _decision_grants(w))
    # reverse check: the hole is real, the publisher can forge both rows
    _publisher_insert(w, OWNER_ROW, (_uid(), w.owner, "forged:1", "0" * 64))
    _publisher_insert(w, TOLERANCE_ROW, (_uid(), w.owner, "forged:2"))
    before = w.count("reconciliation_decisions")

    _revoke(w)
    grants = _decision_grants(w)
    assert grants and all("INSERT" not in g for g in grants), grants
    assert any("GRANT SELECT ON" in g for g in grants)
    _publisher_refused(w, OWNER_ROW, (_uid(), w.owner, "forged:3", "0" * 64))
    _publisher_refused(w, TOLERANCE_ROW, (_uid(), w.owner, "forged:4"))
    assert w.count("reconciliation_decisions") == before

    # re-run: REVOKE IF EXISTS warns, --apply finds its version row
    _revoke(w)
    assert _decision_grants(w) == grants
    _publisher_refused(w, OWNER_ROW, (_uid(), w.owner, "forged:5", "0" * 64))

    # the publisher still reads decisions and publishes
    assert w.publish(c).generation_no == 1


def test_revoke_is_noop_on_a_post_1606_database(world: World):
    w = world
    before = _decision_grants(w)
    assert before and all("INSERT" not in g for g in before), before
    _revoke(w)
    assert _decision_grants(w) == before
    _publisher_refused(w, OWNER_ROW, (_uid(), w.owner, "forged:6", "0" * 64))
    assert w.publish(cand(w, [pos(w.inst[1], "2", "20")])).generation_no == 1


def test_revoke_ignores_an_unknown_role(world: World):
    lines: list[str] = []
    assert mr.run(["--emit-grants=roles"], out=lines.append) == 0
    text = "\n".join(lines).replace("'pdp_publisher'", "'pdp_never_created_1670'")
    for stmt in _scoped(text, world.s.tag, "openbb_portfolio", world.s.core_db):
        _exec(world.admin(), stmt)  # warning only, no error

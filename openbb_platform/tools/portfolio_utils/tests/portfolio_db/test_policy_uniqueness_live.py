"""Opt-in live test: ``approval_policies`` uniqueness includes ``mode`` (#1618).

Runs core, facts and publication as ``pdp_migrator`` on a THROWAWAY MySQL 8.4
(the ``applied`` fixture of ``test_ddl_live_smoke.py``; same gate, loopback only,
never port 3306, scratch schemas and users dropped afterwards), then
``migrate_policy_uniqueness`` as the same migrator user::

    docker run -d --rm --name pdp-smoke -p 127.0.0.1:34050:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34050' pytest -m integration \
        tests/portfolio_db/test_policy_uniqueness_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811,T201

from __future__ import annotations

from datetime import datetime

import pytest
from portfolio_utils.portfolio_db import migrate_policy_uniqueness as mpu

from .test_ddl_live_smoke import (
    Schemas,
    _base,
    _count,
    _exec,
    _offline,
    _rejected,
    _run_portfolio,
    _uid,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

START = datetime(2026, 1, 1)
ER_DUP_ENTRY = 1062


def _policy(conn, db: str, owner: str, mode: str, account=None) -> str:
    pid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.approval_policies (id, owner_id, account_id, resource,"
        " mode, effective_from, policy_epoch) VALUES (%s,%s,%s,'activities',%s,%s,1)",
        (pid, owner, account, mode, START),
    )
    return pid


def _policy_sql(db, owner, mode):
    return (
        f"INSERT INTO `{db}`.approval_policies (id, owner_id, resource, mode,"
        " effective_from, policy_epoch) VALUES (%s,%s,'activities',%s,%s,1)",
        (_uid(), owner, mode, START),
    )


def _key_columns(conn, db: str) -> list[str]:
    rows = _exec(
        conn,
        "SELECT COLUMN_NAME FROM information_schema.STATISTICS WHERE"
        " TABLE_SCHEMA = %s AND TABLE_NAME = 'approval_policies' AND"
        " INDEX_NAME = 'uq_approval_policies' ORDER BY SEQ_IN_INDEX",
        (db,),
    ).fetchall()
    return [r[0] for r in rows]


def _decision(conn, db, owner, outcome, klass, policy):
    _exec(
        conn,
        f"INSERT INTO `{db}`.reconciliation_decisions (id, owner_id, candidate_ref,"
        " compared_source_kind, discrepancy_class, outcome, decided_by,"
        " approval_policy_id, decided_at, policy_epoch) VALUES"
        " (%s,%s,'cand','snaptrade',%s,%s,'auto_policy',%s,NOW(6),1)",
        (_uid(), owner, klass, outcome, policy),
    )


def test_mode_joins_the_key_and_both_auto_policies_share_a_start(applied: Schemas):
    db = applied.core_db
    conn = applied.admin()
    owner, account = _base(conn, db, applied.tag)
    tolerance = _policy(conn, db, owner, "auto_within_tolerance")

    # before: a second mode at the same start collides with the first
    assert _key_columns(conn, db) == [
        "owner_id",
        "account_scope",
        "resource",
        "effective_from",
    ]
    _rejected(conn, *_policy_sql(db, owner, "auto_source_cancellation"), ER_DUP_ENTRY)

    # apply as pdp_migrator; the second run is a recorded no-op
    for _ in range(2):
        assert _run_portfolio(applied, mpu.MIGRATION) == 0
    assert _key_columns(conn, db) == list(mpu.KEY_COLUMNS)

    cancel = _policy(conn, db, owner, "auto_source_cancellation")
    manual = _policy(conn, db, owner, "manual")
    scoped = _policy(conn, db, owner, "auto_within_tolerance", account)
    assert len({tolerance, cancel, manual, scoped}) == 4
    # same mode, same scope, same start is still one policy
    for mode in ("auto_within_tolerance", "auto_source_cancellation", "manual"):
        _rejected(conn, *_policy_sql(db, owner, mode), ER_DUP_ENTRY)

    # the #1606 trigger still pairs each auto row with its own policy kind
    _decision(conn, db, owner, "accepted", "none", tolerance)
    _decision(conn, db, owner, "rejected", "cancelled_at_source", cancel)
    _rejected(
        conn,
        f"INSERT INTO `{db}`.reconciliation_decisions (id, owner_id, candidate_ref,"
        " compared_source_kind, discrepancy_class, outcome, decided_by,"
        " approval_policy_id, decided_at, policy_epoch) VALUES"
        " (%s,%s,'cand','snaptrade','none','accepted','auto_policy',%s,NOW(6),1)",
        (_uid(), owner, cancel),
        1644,
    )
    print(
        "live counts:",
        {
            "policies": _count(conn, f"SELECT COUNT(*) FROM `{db}`.approval_policies"),
            "decisions": _count(
                conn, f"SELECT COUNT(*) FROM `{db}`.reconciliation_decisions"
            ),
        },
    )
    conn.close()


def test_guard_skips_an_already_widened_key(applied: Schemas):
    """A partial run (key swapped, version row missing) re-runs cleanly."""
    db = applied.core_db
    conn = applied.admin()
    assert _run_portfolio(applied, mpu.MIGRATION) == 0
    _exec(
        conn,
        f"DELETE FROM `{db}`.schema_migrations WHERE name = %s",
        (mpu.MIGRATION_NAME,),
    )
    assert _run_portfolio(applied, mpu.MIGRATION) == 0
    assert _key_columns(conn, db) == list(mpu.KEY_COLUMNS)
    assert (
        _count(
            conn,
            f"SELECT COUNT(*) FROM `{db}`.schema_migrations WHERE name = %s",
            (mpu.MIGRATION_NAME,),
        )
        == 1
    )
    conn.close()

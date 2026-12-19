"""Opt-in live test: owner sweep classification on MySQL 8.4 (#1634).

Runs core, facts, publication, compat and connector guards (the FS-028
``world`` fixture), then ``migrate_sweep_classification`` as ``pdp_migrator``
with its emitted grants, and works only as users holding the restricted roles:
the classification as ``pdp_owner_control``, publications as ``pdp_publisher``,
reads as ``pdp_reader``. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306, scratch schemas and
users dropped afterwards). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import date, datetime

import pymysql
import pytest
from portfolio_utils.import_wizard import (
    account_value as av,
    advisor_canonical as ac,
)
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db import (
    migrate_sweep_classification as m,
    sweep_classification as sc,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp

from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _run_portfolio,
    _scoped,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import T0, World, cand, pos, val, world

pytestmark = pytest.mark.integration

ER_SIGNAL, ER_TABLE, ER_COLUMN = 1644, 1142, 1143
NOW = datetime(2026, 12, 2, 12, 0, 0)
AT = date(2026, 12, 2)


class Env:
    def __init__(self, w: World) -> None:
        self.w = w
        self.grants("roles")
        for _ in range(2):  # the second run is a recorded no-op
            assert _run_portfolio(w.s, m.MIGRATION) == 0
        self.grants("tables")
        self.owner_control = _user_for(w.admin(), w.s.cfg, w.s.tag, "owner_control")
        w.s.users.append(self.owner_control[0])

    def grants(self, phase: str) -> None:
        lines: list[str] = []
        assert m.run([f"--emit-grants={phase}"], out=lines.append) == 0
        text = "\n".join(lines)
        for stmt in _scoped(text, self.w.s.tag, "openbb_portfolio", self.w.s.core_db):
            _exec(self.w.admin(), stmt)

    def control_conn(self):
        c = _connect(self.w.s.cfg, self.w.s.core_db, *self.owner_control)
        c.autocommit(False)
        return c

    def classify(self, inst: str, counted: str, start=date(2026, 12, 1), **kw):
        conn = self.control_conn()
        try:
            return sc.record_classification(
                conn,
                sc.ClassificationRequest(
                    kw.pop("owner", self.w.owner),
                    kw.pop("account", self.w.account),
                    inst,
                    counted,
                    start,
                ),
                apply=kw.pop("apply", True),
                database=self.w.s.core_db,
            )
        finally:
            conn.close()

    def source(self) -> pm_canonical.CanonicalPositions:
        target = SqlTarget("live", self.w.reader_conn, "mysql")
        return pm_canonical.CanonicalPositions(target, self.w.owner, clock=lambda: NOW)


@pytest.fixture
def env(world: World) -> Env:
    return Env(world)


def _err(exc: pymysql.MySQLError) -> int:
    return int(exc.args[0])


def _publish_sweep_account(w: World) -> str:
    """VTI-like holding + an unresolved cash-equivalent sweep + a cash balance."""
    a, _b, core = w.inst
    held = {"cash_equivalent": False, "counted_in_cash": "no"}
    sweep = {"cash_equivalent": True, "counted_in_cash": "unresolved"}
    rows = [
        dataclasses.replace(pos(a, "10", "1000"), **held),
        dataclasses.replace(pos(core, "25", "25"), **sweep),
    ]
    w.publish(cand(w, rows))
    w.publish(
        cand(
            w,
            [],
            resource="balances",
            completeness="complete",
            positions=(),
            balances=(sp.BalanceRow("cash", "USD", val("25")),),
        )
    )
    return core


def test_classification_clears_sweep_unresolved_for_both_readers(env: Env):
    w = env.w
    core = _publish_sweep_account(w)
    before = env.source().read("2026-12-02")
    assert before.provenance.coverage[0]["cash"] == "unresolved"

    dry = env.classify(core, "yes", apply=False)
    assert not dry.applied and w.count(m.TABLE) == 0
    done = env.classify(core, "yes")
    assert done.applied and w.count(m.TABLE) == 1

    got = env.source().read("2026-12-02")
    cov = got.provenance.coverage[0]
    assert cov["cash"] == "present" and cov["sweep_classified"] == 1
    # counted once: the sweep is inside the 25 cash balance, not added again
    values = {p.symbol: p.value for p in got.positions}
    assert values == {"AAA": 1000.0, "CASH": 25.0}

    # the advisor values only accounts with an approved register label
    _exec(
        w.admin(),
        "UPDATE accounts SET legacy_label='Brokerage (****0001)' WHERE id=%s",
        (w.account,),
    )
    read = ac.AdvisorCanonical(env.source(), _Prefer()).read(AT)
    (acct,) = read.broker.values()
    value = av.resolve(acct.facts, AT, "snaptrade", sweep=acct.sweep)
    assert value.blockers == () and str(value.total) == "1025.00000000"


class _Prefer:  # duck-typed precedence: SnapTrade for every resource
    def lookup(self, account_id, resource, day):  # noqa: ARG002
        return type("R", (), {"preferred_source": "snaptrade"})()


def test_classification_rows_are_append_only_and_role_scoped(env: Env):
    w = env.w
    core = _publish_sweep_account(w)
    env.classify(core, "no")
    conn = env.control_conn()
    try:
        for sql in (
            f"UPDATE {m.TABLE} SET counted_in_cash='yes'",
            f"DELETE FROM {m.TABLE}",
        ):
            with pytest.raises(pymysql.MySQLError) as info:
                _exec(conn, sql)
            assert _err(info.value) == ER_TABLE  # no UPDATE/DELETE privilege
        # column INSERT only: a column outside the grant is refused
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(conn, f"INSERT INTO {m.TABLE} (created_at) VALUES (NOW(6))")
        assert _err(info.value) == ER_COLUMN
    finally:
        conn.close()
    # the triggers refuse even the administrator
    for sql in (
        f"UPDATE {m.TABLE} SET counted_in_cash='yes'",
        f"DELETE FROM {m.TABLE}",
    ):
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(w.admin(), sql)
        assert _err(info.value) == ER_SIGNAL
    # the reader reads, never writes
    reader = w.reader_conn()
    try:
        assert _exec(reader, f"SELECT COUNT(*) FROM {m.TABLE}").fetchone()[0] == 1
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(reader, f"DELETE FROM {m.TABLE}")
        assert _err(info.value) == ER_TABLE
    finally:
        reader.close()


def test_writer_refuses_unknown_or_excluded_accounts(env: Env):
    w = env.w
    core = _publish_sweep_account(w)
    other = "00000000-0000-4000-8000-0000000000ff"
    with pytest.raises(sc.ClassificationRefused) as info:
        env.classify(core, "yes", account=other)
    assert info.value.code == "account_not_found"
    with pytest.raises(sc.ClassificationRefused) as info:
        env.classify(other, "yes")
    assert info.value.code == "instrument_not_found"
    _exec(
        w.admin(),
        "UPDATE accounts SET lifecycle='excluded' WHERE id=%s",
        (w.account,),
    )
    with pytest.raises(sc.ClassificationRefused) as info:
        env.classify(core, "yes")
    assert info.value.code == "account_excluded"
    assert w.count(m.TABLE) == 0

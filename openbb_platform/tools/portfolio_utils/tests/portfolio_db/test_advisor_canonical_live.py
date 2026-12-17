"""Opt-in live test: advisor canonical reader SQL on the real DDL (#1573).

Same gating and throwaway-server rules as ``test_pm_canonical_live.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306). The reader connects as
a user holding only ``pdp_reader`` with the emitted grants. All data is
synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from portfolio_utils.import_wizard import (
    account_value as av,
    advisor_canonical as ac,
)
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.pm import canonical
from portfolio_utils.portfolio_db.publish import snapshots as sp

from .test_ddl_live_smoke import (
    _account,
    _exec,
    _household,
    _offline,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import World, cand, pos, val, world

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 2, 12, 0, 0)
DAY = date(2026, 12, 2)
LABEL = "Brokerage ****0001"


def _reader(w: World) -> ac.AdvisorCanonical:
    target = SqlTarget("live", w.reader_conn, "mysql")
    return ac.AdvisorCanonical(
        canonical.CanonicalPositions(target, w.owner, clock=lambda: NOW)
    )


def _map(w: World, account: str, label: str) -> None:
    _exec(
        w.admin(),
        "UPDATE accounts SET legacy_label=%s WHERE id=%s",
        (label, account),
    )


def _held(inst: str, units: str, mv: str) -> sp.PositionRow:
    """Build a security position known not to be a cash equivalent."""
    return dataclasses.replace(
        pos(inst, units, mv), cash_equivalent=False, counted_in_cash="no"
    )


def _balances(w: World, account: str, **kw) -> sp.SnapshotCandidate:
    return cand(
        w,
        [],
        account_id=account,
        resource="balances",
        completeness="complete",
        positions=(),
        balances=(sp.BalanceRow("cash", "USD", val("25.5")),),
        **kw,
    )


def test_accepted_generations_resolve_once_as_pdp_reader(world: World):
    w = world
    a, b, _c = w.inst
    _map(w, w.account, LABEL)
    w.publish(cand(w, [_held(a, "10", "100"), _held(b, "1", "50")]))
    w.publish(_balances(w, w.account))
    hh = _household(w.admin(), w.s.core_db, w.owner, "h2")
    other = _account(w.admin(), w.s.core_db, w.owner, hh, "Roth ...0003")
    w.link(other)
    w.publish(cand(w, [pos(a, "1", "7")], account_id=other))  # no approved label
    read = _reader(w).read(DAY)
    assert set(read.broker) == {LABEL} and read.unmapped == 1
    facts = read.broker[LABEL].facts
    assert len(facts) == 1 and facts[0].balances_batch == "batch:live"
    value = av.resolve(facts, DAY)
    assert (value.total, value.method, value.blockers) == (
        Decimal("175.5"),
        "components",
        (),
    )
    assert ac.ai_context(read)["account_counts"]["unmapped"] == 1


def test_before_the_first_snapshot_is_no_historical_snapshot(world: World):
    w = world
    _map(w, w.account, LABEL)
    w.publish(cand(w, [pos(w.inst[0], "1", "1")]))
    read = _reader(w).read(date(2026, 1, 1))
    assert read.cache_state == ac.NO_HISTORICAL_SNAPSHOT
    assert av.resolve(read.broker[LABEL].facts, date(2026, 1, 1)).blockers == (
        av.NO_FACTS,
    )


def test_unresolved_sweep_flag_blocks_never_double_counts(world: World):
    # the publisher's default (cash_equivalent NULL, counted_in_cash unresolved)
    # may be a core sweep already inside cash: the resolver must not guess
    w = world
    _map(w, w.account, LABEL)
    w.publish(cand(w, [pos(w.inst[0], "10", "100")]))
    w.publish(_balances(w, w.account))
    value = av.resolve(_reader(w).read(DAY).broker[LABEL].facts, DAY)
    assert value.total is None and value.blockers == (av.SWEEP_UNRESOLVED,)


def test_source_precedence_is_readable_as_pdp_reader(world: World):
    # the emitted pdp_reader grant covers source_precedence (#1573): the owner's
    # rule picks the source; without the grant the read would block, not guess
    w = world
    _map(w, w.account, LABEL)
    w.publish(cand(w, [_held(w.inst[0], "10", "100")]))
    w.publish(_balances(w, w.account))
    for resource in ("positions", "balances"):
        _exec(
            w.admin(),
            "INSERT INTO source_precedence (id, owner_id, account_id, resource,"
            " preferred_source_kind, fallback_rule, effective_from, effective_to,"
            " policy_epoch) VALUES (UUID(), %s, %s, %s, 'snaptrade', 'none',"
            " '2026-01-01 00:00:00', NULL, 1)",
            (w.owner, w.account, resource),
        )
    read = _reader(w).read(DAY)
    lookup = read.broker[LABEL].precedence
    assert isinstance(lookup, ac.StoredPrecedence) and lookup.readable
    assert lookup.lookup(w.account, "balances", DAY).preferred_source == "snaptrade"


def test_market_day_bound_matches_the_resolver(world: World):
    # 02:00 UTC Dec 2 is 21:00 ET Dec 1: a Dec 1 fact for both readers
    w = world
    _map(w, w.account, LABEL)
    late = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
    w.publish(cand(w, [_held(w.inst[0], "1", "5")], as_of=late))
    read = _reader(w).read(date(2026, 12, 1))
    assert read.provenance.as_of == "2026-12-01"
    assert read.provenance.excluded_after_as_of == 0

"""Opt-in live rollback drill: CSV-only state survives a connector disable (#1585).

PRD SC-014 / AT-25 / NFR-005, runbook ``docs/operations/portfolio-data-platform-runbook.md``.
Publishes synthetic CSV and SnapTrade data, then runs the connector part of the
immediate rollback (pause, then local disconnect) through the real
:class:`ConnectorControl` over MySQL and checks that:

* every CSV-sourced row is byte-for-byte unchanged (fingerprint before/after);
* SnapTrade publication is refused (stale epoch, then the paused/disconnected
  state), and nothing new is committed;
* SnapTrade history is retained (nothing is deleted by disabling);
* CSV publication still works and a read-only reader still sees the data.

Gated and guarded exactly like ``test_ddl_live_smoke.py``: a THROWAWAY loopback
server, never port 3306, scratch schemas dropped afterwards. Driven by
``scripts/pdp_rollback_drill.sh`` (throwaway ``mysql:8.4`` on port 34063). All
data is synthetic; no SnapTrade or brokerage call is made.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db.publish import snapshots as sp

from . import test_snapshot_publisher_live as sl
from .test_ddl_live_smoke import (
    _exec,
    _offline,
    applied,
    schemas,
    smoke,
)
from .test_publish_fence_live import control_for, refused
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

_CSV_FINGERPRINT = (
    "SELECT s.id, s.resource, s.source_kind, s.valid_as_of, s.row_count,"
    " s.candidate_sha256, p.instrument_id, p.units, p.market_value"
    " FROM account_snapshots s LEFT JOIN position_snapshots p"
    " ON p.snapshot_id = s.id WHERE s.source_kind = 'csv_import'"
    " ORDER BY s.id, p.instrument_id"
)
_SNAPTRADE_COUNT = (
    "SELECT COUNT(*) FROM account_snapshots WHERE source_kind='snaptrade'"
)


def _csv_state(w: World) -> list[tuple]:
    return list(_exec(w.admin(), _CSV_FINGERPRINT).fetchall())


def _snaptrade_snapshots(w: World) -> int:
    return int(_exec(w.admin(), _SNAPTRADE_COUNT).fetchone()[0])


def test_connector_disable_leaves_csv_only_state_intact(world: World):
    w = world
    control = control_for(w)
    # Synthetic CSV baseline, then a SnapTrade snapshot that supersedes it.
    csv = w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[0], "10", "100"), sl.pos(w.inst[1], "5", "50")],
            source_kind="csv_import",
        )
    )
    assert csv.outcome == sp.OUTCOME_PUBLISHED
    snap = w.publish(
        sl.cand(w, [sl.pos(w.inst[2], "1", "1")], as_of=sl.T0 + timedelta(days=1))
    )
    assert snap.outcome == sp.OUTCOME_PUBLISHED
    before_csv = _csv_state(w)
    assert len(before_csv) == 2
    before_snap = _snaptrade_snapshots(w)
    assert before_snap == 1

    # Rollback steps 1-2: stop new publication (epoch bump) and fence stale work.
    epoch = control.pause(w.owner, "snaptrade")
    assert (
        refused(lambda: w.publish(sl.cand(w, [sl.pos(w.inst[2], "2", "2")], epoch=1)))
        == "policy_epoch_changed"
    )
    paused = sl.cand(
        w, [sl.pos(w.inst[2], "2", "2")], as_of=sl.T0 + timedelta(days=2), epoch=epoch
    )
    assert refused(lambda: w.publish(paused)) == "connector_paused"
    # Disconnect the connector path locally (locks the credential reference).
    epoch = control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    gone = sl.cand(
        w, [sl.pos(w.inst[2], "3", "3")], as_of=sl.T0 + timedelta(days=3), epoch=epoch
    )
    assert refused(lambda: w.publish(gone)) == "connector_disconnected"

    # SC-014: CSV-only state is exactly what it was; SnapTrade history retained.
    assert _csv_state(w) == before_csv
    assert _snaptrade_snapshots(w) == before_snap

    # AT-25: the CSV flow still publishes, and read-only analytics still read.
    csv2 = sl.cand(
        w,
        [sl.pos(w.inst[0], "11", "110")],
        as_of=sl.T0 + timedelta(days=4),
        epoch=epoch,
        source_kind="csv_import",
    )
    assert w.publish(csv2).outcome == sp.OUTCOME_PUBLISHED
    assert {r["id"] for r in _csv_rows(w)} >= {r[0] for r in before_csv}
    assert sl._view(w, "compat_portfolio_positions")  # reader still sees data


def _csv_rows(w: World) -> list[dict]:
    cur = _exec(
        w.admin(), "SELECT id FROM account_snapshots WHERE source_kind='csv_import'"
    )
    return [{"id": r[0]} for r in cur.fetchall()]

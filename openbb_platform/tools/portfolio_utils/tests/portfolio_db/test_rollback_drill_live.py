"""Opt-in live rollback drill: CSV-only state survives a connector disable (#1585).

PRD SC-014 / AT-25 / NFR-005, runbook ``docs/operations/portfolio-data-platform-runbook.md``.
Publishes synthetic CSV and SnapTrade data (position snapshots and activities),
then runs the connector part of the immediate rollback (pause, then local
disconnect) through the real :class:`ConnectorControl` over MySQL and checks:

* every column of every snapshot, position, activity, receipt and generation row
  (CSV and SnapTrade) is unchanged by the disable (full-row fingerprint);
* SnapTrade publication (snapshots and activities) is refused: stale epoch, then
  paused / disconnected, and nothing new is committed;
* CSV publication (snapshot and activity) still works, and the earlier rows are
  still present; the legacy compat view returns the same rows before and after.

Scope: positions snapshots and activities. Balances, BofA flows and the legacy
compat tables are not exercised here (runbook gap G-5).

Gated and guarded exactly like ``test_ddl_live_smoke.py``: a THROWAWAY loopback
server, never port 3306, scratch schemas dropped afterwards. Driven by
``scripts/pdp_rollback_drill.sh`` (throwaway ``mysql:8.4`` on port 34063). All
data is synthetic; no SnapTrade or brokerage call is made.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db.publish import snapshots as sp

from . import (
    test_activity_publisher_live as al,
    test_snapshot_publisher_live as sl,
)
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

# Every table the CSV and connector flows write; dumped with all columns.
_TABLES = (
    "account_snapshots",
    "position_snapshots",
    "canonical_generations",
    "ingest_receipts",
    "source_lineage",
    "activities",
    "activity_revisions",
    "activity_source_links",
)


def _dump(w: World) -> dict[str, list[tuple]]:
    """All columns of all rows, in a stable order (ids are stable within a run)."""
    out: dict[str, list[tuple]] = {}
    for table in _TABLES:
        rows = _exec(w.admin(), f"SELECT * FROM {table}").fetchall()
        out[table] = sorted(rows, key=repr)
    return out


def _csv_activity(w: World, key: str, ref: str, epoch: int):
    c = al.cand(w, [al.row(w, key=key)], ref=ref, epoch=epoch)
    return dataclasses.replace(c, source_kind="csv_import")


def test_connector_disable_leaves_csv_only_state_intact(world: World):
    w = world
    control = control_for(w)
    # Synthetic CSV baseline, then SnapTrade data that supersedes it.
    csv = w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[0], "10", "100"), sl.pos(w.inst[1], "5", "50")],
            source_kind="csv_import",
        )
    )
    assert csv.outcome == sp.OUTCOME_PUBLISHED
    assert (
        al.publish(w, _csv_activity(w, "csv_import:k0001", "csv:1", 1)).outcome
        == "published"
    )
    snap = w.publish(
        sl.cand(w, [sl.pos(w.inst[2], "1", "1")], as_of=sl.T0 + timedelta(days=1))
    )
    assert snap.outcome == sp.OUTCOME_PUBLISHED
    act = al.publish(
        w, al.cand(w, [al.row(w, key="snaptrade:bind1:acct1:k0002")], ref="batch:2")
    )
    assert act.outcome == "published"
    before = _dump(w)
    assert len(before["account_snapshots"]) == 2
    assert len(before["activity_revisions"]) == 2
    view_before = sorted(sl._view(w, "compat_portfolio_positions"), key=repr)
    assert view_before

    # Rollback steps 1-2: stop new publication (epoch bump) and fence stale work.
    epoch = control.pause(w.owner, "snaptrade")
    stale = sl.cand(w, [sl.pos(w.inst[2], "2", "2")], epoch=1)
    assert refused(lambda: w.publish(stale)) == "policy_epoch_changed"
    paused = sl.cand(
        w, [sl.pos(w.inst[2], "2", "2")], as_of=sl.T0 + timedelta(days=2), epoch=epoch
    )
    assert refused(lambda: w.publish(paused)) == "connector_paused"
    assert (
        refused(
            lambda: al.publish(
                w,
                al.cand(
                    w,
                    [al.row(w, key="snaptrade:bind1:acct1:k0003")],
                    ref="batch:3",
                    epoch=epoch,
                ),
            )
        )
        == "connector_paused"
    )
    # Disconnect the connector path locally (locks the credential reference).
    epoch = control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    gone = sl.cand(
        w, [sl.pos(w.inst[2], "3", "3")], as_of=sl.T0 + timedelta(days=3), epoch=epoch
    )
    assert refused(lambda: w.publish(gone)) == "connector_disconnected"

    # SC-014: every stored row is exactly as it was (CSV intact, history kept).
    assert _dump(w) == before
    assert sorted(sl._view(w, "compat_portfolio_positions"), key=repr) == view_before

    # AT-25: the CSV flows still publish; earlier rows are still present.
    csv2 = w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[0], "11", "110")],
            as_of=sl.T0 + timedelta(days=4),
            epoch=epoch,
            source_kind="csv_import",
        )
    )
    assert csv2.outcome == sp.OUTCOME_PUBLISHED
    act2 = al.publish(w, _csv_activity(w, "csv_import:k0004", "csv:4", epoch))
    assert act2.outcome == "published"
    after = _dump(w)
    for table in _TABLES:
        if table != "canonical_generations":  # a new generation updates pointers
            assert set(before[table]) <= set(after[table]), table
    assert len(after["account_snapshots"]) == 3
    assert len(after["activity_revisions"]) == 3
    assert csv2.snapshot_id in {r[0] for r in after["account_snapshots"]}

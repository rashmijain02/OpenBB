"""Opt-in live rollback drill: CSV-only state survives a connector disable (#1585).

PRD SC-014 / AT-25 / NFR-005, runbook ``docs/operations/portfolio-data-platform-runbook.md``.
Publishes synthetic CSV and SnapTrade data (position snapshots, balances and
activities), imports synthetic Bank of America transactions through the real
import-wizard path, then runs the connector part of the immediate rollback (pause, then local
disconnect) through the real :class:`ConnectorControl` over MySQL and checks:

* every column of every snapshot, position, balance, activity, receipt and
  generation row (CSV and SnapTrade) is unchanged by the disable (full-row
  fingerprint);
* SnapTrade publication (position snapshots, balances and activities) is refused:
  stale epoch, then paused / disconnected, and nothing new is committed;
* CSV publication (position snapshot, balances and activity) still works, and the
  earlier rows are still present;
* legacy compat (runbook gap G-5): every column of every row of every table in a
  scratch legacy schema (Fidelity legacy tables, equity tables and
  ``bank_transactions``) and of every compat view in the canonical schema
  (``compat_portfolio_*`` and every ``legacy_*`` definer view) is identical before
  and after the disable;
* Bank of America flows: BofA is a CSV import source of the import wizard
  (``importers.extract_bofa``). Its transactions are published by
  ``SqlTarget.publish`` into the LEGACY ``bank_transactions`` table (a separate
  schema, read through ``legacy_bank_transactions``); no BofA row exists in the PDP
  canonical tables and the connector control plane has no path to it. The test
  imports synthetic BofA checking and card files through that real path and
  asserts the rows are unchanged by the disable and that a re-import still works
  (all rows skipped as duplicates). No PDP-DB BofA path is invented.

Gated and guarded exactly like ``test_ddl_live_smoke.py``: a THROWAWAY loopback
server, never port 3306, scratch schemas dropped afterwards. Driven by
``scripts/pdp_rollback_drill.sh`` (throwaway ``mysql:8.4`` on port 34063). All
data is synthetic; no SnapTrade or brokerage call is made.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
import re
from datetime import timedelta
from pathlib import Path

import pytest
from portfolio_utils.import_wizard.importers import Context, extract
from portfolio_utils.import_wizard.publish import BANK_COLUMNS, SqlTarget
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.portfolio_db import migrate_compat_views as mv
from portfolio_utils.portfolio_db.publish import snapshots as sp

from . import (
    test_activity_publisher_live as al,
    test_snapshot_publisher_live as sl,
)
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _scoped,
    applied,
    schemas,
    smoke,
)
from .test_legacy_import_live import legacy
from .test_publish_fence_live import control_for, refused
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

# Every table the CSV and connector flows write; dumped with all columns.
_TABLES = (
    "account_snapshots",
    "position_snapshots",
    "balances",
    "canonical_generations",
    "ingest_receipts",
    "source_lineage",
    "activities",
    "activity_revisions",
    "activity_source_links",
)


_BOFA_FIXTURES = (
    ("bofa_checking_synthetic.csv", "checking", "Checking 0000-1234"),
    ("bofa_credit_card_synthetic.csv", "credit_card", "Card 9876"),
)
_FIX = Path(__file__).parent.parent / "import_wizard" / "fixtures"


def _dump(w: World, legacy_name: str | None = None) -> dict[str, list[tuple]]:
    """All columns of all rows, in a stable order (ids are stable within a run).

    With ``legacy_name`` it also covers every base table of the scratch legacy
    schema and every compat view (``SELECT *``) of the canonical schema.
    """
    out: dict[str, list[tuple]] = {}
    for table in _TABLES:
        rows = _exec(w.admin(), f"SELECT * FROM {table}").fetchall()
        out[table] = sorted(rows, key=repr)
    if legacy_name is not None:
        names = _exec(
            w.admin(),
            "SELECT TABLE_NAME FROM information_schema.TABLES"
            " WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'",
            (legacy_name,),
        ).fetchall()
        for (name,) in names:
            rows = _exec(w.admin(), f"SELECT * FROM `{legacy_name}`.`{name}`")
            out[f"legacy:{name}"] = sorted(rows.fetchall(), key=repr)
        views = _exec(
            w.admin(),
            "SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA=%s",
            (w.s.core_db,),
        ).fetchall()
        for (name,) in views:
            rows = _exec(w.admin(), f"SELECT * FROM `{name}`")
            out[f"view:{name}"] = sorted(rows.fetchall(), key=repr)
    return out


def _legacy_views(w: World, legacy_name: str) -> None:
    """Create every ``legacy_*`` definer view (the owner steps, as the scratch admin)."""
    tag = w.s.tag
    mig = mv.build_migration(legacy_name)
    assert mig.grants is not None
    for stmt in _scoped(mig.grants(), tag, mv.DB, w.s.core_db):
        _exec(w.admin(), stmt)
    for table in mig.tables:
        ddl = table.ddl.replace("'pdp_view_definer'", f"'{tag}_pdp_view_definer'")
        _exec(w.admin(), ddl)


def _bofa_import(w: World, legacy_name: str) -> dict[str, int]:
    """Import the synthetic BofA files through the real wizard extract + publish path."""
    totals = {"inserted": 0, "skipped_duplicate": 0}
    target = SqlTarget(
        "scratch-legacy", lambda: _connect(w.s.cfg, legacy_name), "mysql"
    )
    for name, doc_type, label in _BOFA_FIXTURES:
        data = (_FIX / name).read_bytes()
        result = validate(data, name)
        assert result.ok, result.reason
        out = extract(result.rows, Context("bofa", doc_type, account_label=label))
        assert not out.problem
        bank = [
            {
                c: dict(
                    r.values,
                    source_file_sha256="e" * 64,
                    source_line=r.line,
                    import_receipt_id="f" * 64,
                    importer=out.importer,
                    importer_version="1",
                ).get(c)
                for c in BANK_COLUMNS
            }
            for r in out.records
        ]
        counts = target.publish([], bank, [])["bank_transactions"]
        totals["inserted"] += counts["inserted"]
        totals["skipped_duplicate"] += counts["skipped_duplicate"]
    return totals


def _balances(w: World, amount: str, *, as_of, epoch: int = 1, kind="snaptrade"):
    return sl.cand(
        w,
        [],
        as_of=as_of,
        epoch=epoch,
        resource="balances",
        completeness="complete",
        positions=(),
        balances=(sp.BalanceRow("cash", "USD", sl.val(amount)),),
        source_kind=kind,
    )


def _csv_activity(w: World, key: str, ref: str, epoch: int):
    c = al.cand(w, [al.row(w, key=key)], ref=ref, epoch=epoch)
    return dataclasses.replace(c, source_kind="csv_import")


def test_connector_disable_leaves_csv_only_state_intact(world: World, legacy):
    w = world
    legacy_name, _lconn = legacy
    # G-5: legacy compat views over the scratch legacy schema, and BofA flows.
    _legacy_views(w, legacy_name)
    bofa = _bofa_import(w, legacy_name)
    assert bofa == {"inserted": 8, "skipped_duplicate": 0}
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
    # Balances: a CSV generation, then a SnapTrade one that supersedes it.
    csv_bal = w.publish(_balances(w, "100.5", as_of=sl.T0, kind="csv_import"))
    assert csv_bal.outcome == sp.OUTCOME_PUBLISHED
    snap_bal = w.publish(_balances(w, "200.25", as_of=sl.T0 + timedelta(days=1)))
    assert snap_bal.outcome == sp.OUTCOME_PUBLISHED
    before = _dump(w, legacy_name)
    assert len(before["account_snapshots"]) == 4
    assert len(before["balances"]) == 2
    assert len(before["activity_revisions"]) == 2
    assert len(before["legacy:bank_transactions"]) == 8
    assert {"view:compat_portfolio_basket", "view:legacy_bank_transactions"} <= set(
        before
    )
    assert len(before["view:legacy_bank_transactions"]) == 8
    assert before["view:legacy_equity_grants"]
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
    stale_bal = _balances(w, "1", as_of=sl.T0 + timedelta(days=2), epoch=1)
    assert refused(lambda: w.publish(stale_bal)) == "policy_epoch_changed"
    paused_bal = _balances(w, "2", as_of=sl.T0 + timedelta(days=2), epoch=epoch)
    assert refused(lambda: w.publish(paused_bal)) == "connector_paused"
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
    gone_bal = _balances(w, "3", as_of=sl.T0 + timedelta(days=3), epoch=epoch)
    assert refused(lambda: w.publish(gone_bal)) == "connector_disconnected"

    # SC-014: every stored row is exactly as it was (CSV intact, history kept):
    # canonical tables incl. balances, the legacy schema (BofA flows) and every view.
    after_disable = _dump(w, legacy_name)
    assert after_disable == before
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
    bal2 = w.publish(
        _balances(
            w, "300", as_of=sl.T0 + timedelta(days=4), epoch=epoch, kind="csv_import"
        )
    )
    assert bal2.outcome == sp.OUTCOME_PUBLISHED
    act2 = al.publish(w, _csv_activity(w, "csv_import:k0004", "csv:4", epoch))
    assert act2.outcome == "published"
    # BofA import is a legacy-schema path: unaffected, and idempotent on re-import.
    assert _bofa_import(w, legacy_name) == {"inserted": 0, "skipped_duplicate": 8}
    after = _dump(w, legacy_name)
    assert after["legacy:bank_transactions"] == before["legacy:bank_transactions"]
    assert (
        after["view:legacy_bank_transactions"]
        == before["view:legacy_bank_transactions"]
    )
    for table in before:
        if table.startswith("legacy:"):
            assert after[table] == before[table], table
    for table in _TABLES:
        if table != "canonical_generations":  # a new generation updates pointers
            assert set(before[table]) <= set(after[table]), table
    assert len(after["balances"]) == 3
    assert len(after["account_snapshots"]) == 6
    assert len(after["activity_revisions"]) == 3
    assert csv2.snapshot_id in {r[0] for r in after["account_snapshots"]}

"""Publish fence (FS-038 #1579; FR-042, SC-011, AT-21, AT-25), both publishers.

Stale epoch, revoked connection (consent revoked or binding disconnected) and
paused connection each block publication inside the publish transaction, for
the snapshot publisher (#1569) and the activity publisher (#1570). CSV and
manual sources are not fenced by the SnapTrade connector (AT-25). Fakes only;
the live proof is ``test_publish_fence_live.py``.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    erasure_ledger as el,
)
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    snapshots as sp,
)

from . import (
    test_activity_publisher as ta,
    test_snapshot_publisher as ts,
)
from .activity_fakes import FakeConn as ActivityConn
from .snapshot_fakes import FakeConn as SnapshotConn


class Snap:
    name = "snapshot"

    def conn(self):
        c = SnapshotConn()
        c.seed_epoch(ts.OWNER, 1)
        return c

    def cand(self, **kw):
        return ts.cand(**kw)

    def publish(self, conn, c):
        return sp.publish_snapshot(conn, c, approval_ref=ts.approve(conn, c))

    def written(self, conn) -> int:
        return len(conn.committed.receipts) + len(conn.committed.generations)


class Act:
    name = "activity"

    def conn(self):
        c = ActivityConn()
        c.seed_epoch(ta.OWNER, 1)
        return c

    def cand(self, **kw):
        source = kw.get("source_kind", "snaptrade")
        if source != "snaptrade":
            kw["rows"] = (ta.row(key=f"{source}:file1:acct1:aaaa"),)
        return ta.cand(**kw)

    def publish(self, conn, c):
        approvals = ta.approve(conn, c, outcome="accepted")
        return ap.publish_activities(conn, c, approvals=approvals)

    def written(self, conn) -> int:
        return sum(conn.counts().values())


PUBLISHERS = [Snap(), Act()]


@pytest.fixture(params=PUBLISHERS, ids=lambda p: p.name)
def pub(request):
    return request.param


def _refused(pub, conn, c) -> str:
    with pytest.raises(sp.PublishRefused) as info:
        pub.publish(conn, c)
    assert pub.written(conn) == 0
    assert conn.commits == 0
    assert conn.log[-1] == "ROLLBACK"
    return info.value.code


def test_ready_connector_publishes(pub):
    conn = pub.conn()
    res = pub.publish(conn, pub.cand())
    assert res.outcome == "published"
    i = conn.log.index("BEGIN")
    assert conn.log.index(sp.SQL_CONNECTOR_STATES) > i
    assert conn.log.index(sp.SQL_ACTIVE_CONSENT) > i
    assert conn.log.index(sp.SQL_SOURCE_LINK_KINDS) > i


def test_stale_epoch_is_fenced(pub):
    conn = pub.conn()
    c = pub.cand(epoch=1)
    conn.seed_epoch(ts.OWNER, 2)
    assert _refused(pub, conn, c) == "policy_epoch_changed"


@pytest.mark.parametrize(
    ("states", "code"),
    [
        (["paused"], "connector_paused"),
        (["disconnected"], "connector_disconnected"),
        (["ready", "paused"], "connector_paused"),
        (["consent_required"], "connector_not_ready"),
        (["verifying"], "connector_not_ready"),
        (["mapping_required"], "connector_not_ready"),
        ([], "connector_unconfigured"),
    ],
)
def test_paused_or_revoked_connection_is_fenced_at_current_epoch(pub, states, code):
    """A candidate stamped with the *current* epoch still cannot publish."""
    conn = pub.conn()
    conn.committed.connector_states = states
    assert _refused(pub, conn, pub.cand()) == code


def test_revoked_consent_is_fenced(pub):
    conn = pub.conn()
    conn.committed.consent_active = False
    assert _refused(pub, conn, pub.cand()) == "consent_revoked"


@pytest.mark.parametrize("source", ["csv_import", "manual"])
def test_non_connector_sources_are_not_fenced(pub, source):
    """AT-25: pausing SnapTrade never blocks CSV or manual publication."""
    conn = pub.conn()
    conn.committed.connector_states = ["disconnected"]
    conn.committed.consent_active = False
    c = pub.cand(source_kind=source)
    assert pub.publish(conn, c).outcome == "published"
    assert sp.SQL_CONNECTOR_STATES not in conn.log
    assert sp.SQL_SOURCE_LINK_KINDS not in conn.log


def test_replay_of_a_committed_batch_still_reports_after_pause(pub):
    """Exactly-once replays write nothing, so the fence does not hide them."""
    conn = pub.conn()
    c = pub.cand()
    pub.publish(conn, c)
    before = pub.written(conn)
    conn.committed.connector_states = ["paused"]
    assert pub.publish(conn, c).outcome == "already_published"
    assert pub.written(conn) == before


def test_expired_consent_is_fenced(pub):
    """Consent older than the 365-day maximum blocks publication."""
    conn = pub.conn()
    conn.committed.consent_age_days = 366
    assert _refused(pub, conn, pub.cand()) == "consent_expired"


def test_consent_inside_its_window_publishes(pub):
    conn = pub.conn()
    conn.committed.consent_age_days = 364
    assert pub.publish(conn, pub.cand()).outcome == "published"


# --- FS-039 #1580: erasure tombstones and the backup-restore fence ---------------


def _ledger_with(tombstone_id: str, binding: str = "bind-1") -> str:
    ledger = el.ledger_from_env()
    ledger.append(
        cc.Tombstone(
            id=tombstone_id,
            owner_id=ts.OWNER,
            provider="snaptrade",
            binding_id=binding,
            secret_ref_sha256=el.secret_ref_digest("synthetic-key"),
            preview_sha256="b" * 64,
            erased_at=datetime(2026, 12, 17, tzinfo=timezone.utc),
        )
    )
    return os.environ[el.LEDGER_ENV]


def test_restored_db_without_the_ledger_tombstone_is_fenced(pub):
    """PRD 21: after a restore the DB lacks the tombstone; nothing publishes."""
    _ledger_with("t-1", binding="old-binding")
    conn = pub.conn()  # restored DB: binding ready, consent active, no tombstone
    assert _refused(pub, conn, pub.cand()) == "restore_fence_closed"
    conn.committed.tombstones = [("t-1", "old-binding")]  # tombstones re-applied
    assert pub.publish(conn, pub.cand()).outcome == "published"


@pytest.mark.parametrize("where", ["db", "ledger"])
def test_an_erased_binding_never_publishes_even_when_ready(pub, where):
    """A restored 'ready' binding that was erased cannot resurrect."""
    conn = pub.conn()
    if where == "db":
        conn.committed.tombstones = [("t-1", "bind-1")]
        assert _refused(pub, conn, pub.cand()) == "connector_erased"
    else:
        _ledger_with("t-1")  # binding named by the ledger only: fence closed
        assert _refused(pub, conn, pub.cand()) == "restore_fence_closed"


def test_fence_matches_tombstones_by_binding_not_by_id(pub):
    """#1580 review: the DB keeps one tombstone per (owner, binding); a second
    ledger line for the same binding (other id) is satisfied by that row.
    """
    _ledger_with("t-1", binding="old-binding")
    _ledger_with("t-2", binding="old-binding")
    conn = pub.conn()
    conn.committed.tombstones = [("t-2", "old-binding")]
    assert pub.publish(conn, pub.cand()).outcome == "published"


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ("unset", "ledger_unconfigured"),
        ("missing", "ledger_missing"),
        ("corrupt", "ledger_corrupt"),
    ],
)
def test_ledger_problems_fail_closed(pub, monkeypatch, tmp_path, setup, code):
    if setup == "unset":
        monkeypatch.delenv(el.LEDGER_ENV)
    elif setup == "missing":
        monkeypatch.setenv(el.LEDGER_ENV, str(tmp_path / "absent.ledger"))
    else:
        path = _ledger_with("t-1")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("{broken\n")
    conn = pub.conn()
    assert _refused(pub, conn, pub.cand()) == code


@pytest.mark.parametrize("source", ["csv_import", "manual"])
def test_closed_restore_fence_never_blocks_csv_or_manual(pub, monkeypatch, source):
    """FR-046 / AT-25: CSV and BofA publication works with the fence closed."""
    _ledger_with("t-1")
    conn = pub.conn()
    assert pub.publish(conn, pub.cand(source_kind=source)).outcome == "published"
    monkeypatch.delenv(el.LEDGER_ENV)
    conn2 = pub.conn()
    assert pub.publish(conn2, pub.cand(source_kind=source)).outcome == "published"
    assert sp.SQL_TOMBSTONES not in conn2.log


# ---- #1630: candidate source kind vs the account's active source link ------


@pytest.mark.parametrize(
    ("kinds", "code"),
    [
        ([], "source_link_missing"),
        (["csv_legacy"], "source_kind_mismatch"),
        (["csv_import", "manual"], "source_kind_mismatch"),
    ],
)
def test_candidate_source_kind_must_match_an_active_link(pub, kinds, code):
    """A ready connector cannot publish into an account it is not linked to."""
    conn = pub.conn()
    conn.committed.link_kinds = kinds
    assert _refused(pub, conn, pub.cand()) == code


def test_refusal_carries_the_code_only(pub, caplog):
    conn = pub.conn()
    conn.committed.link_kinds = ["csv_legacy"]
    with caplog.at_level("INFO"), pytest.raises(sp.PublishRefused) as info:
        pub.publish(conn, pub.cand())
    assert str(info.value) == "source_kind_mismatch"
    assert "csv_legacy" not in caplog.text
    assert ts.ACCOUNT not in caplog.text and ts.OWNER not in caplog.text
    assert "refused: source_kind_mismatch" in caplog.text


def test_matching_link_among_others_publishes(pub):
    """An account may keep a legacy link next to its SnapTrade link."""
    conn = pub.conn()
    conn.committed.link_kinds = ["csv_legacy", "snaptrade"]
    assert pub.publish(conn, pub.cand()).outcome == "published"


def test_link_is_read_for_the_candidate_account_after_the_connector_fence(pub):
    conn = pub.conn()
    pub.publish(conn, pub.cand())
    assert conn.committed.link_params == [(ts.OWNER, ts.ACCOUNT)]
    log = conn.log
    assert log.index(sp.SQL_ACTIVE_CONSENT) < log.index(sp.SQL_SOURCE_LINK_KINDS)


def test_link_check_runs_after_the_connector_state_check(pub):
    """A paused connector still reports connector_paused, not a link reason."""
    conn = pub.conn()
    conn.committed.connector_states = ["paused"]
    conn.committed.link_kinds = []
    assert _refused(pub, conn, pub.cand()) == "connector_paused"

"""Publish fence (FS-038 #1579; FR-042, SC-011, AT-21, AT-25), both publishers.

Stale epoch, revoked connection (consent revoked or binding disconnected) and
paused connection each block publication inside the publish transaction, for
the snapshot publisher (#1569) and the activity publisher (#1570). CSV and
manual sources are not fenced by the SnapTrade connector (AT-25). Fakes only;
the live proof is ``test_publish_fence_live.py``.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import pytest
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

"""Opt-in live test: header corrections supersede the activity (#1607) on MySQL 8.4.

Every canonical migration runs on a THROWAWAY server through the FS-028
``world`` fixture (``migrate_activity_supersession`` included, applied as
``pdp_migrator`` with its emitted grants), then the restricted roles act:

* the publisher (``pdp_publisher`` only) supersedes an activity whose header the
  source corrected, in one transaction: new activity + revision 1, retiring
  revision on the old one (status ``superseded``), the ``activity_supersessions``
  row and both lifecycle rows (the v2 lifecycle trigger); a replay writes
  nothing; a later correction lands on the live head;
* an automatic approval never publishes it; the publisher has no UPDATE on a
  header column; the supersession table refuses forged, updated and deleted rows;
* as-known-at reads (``pdp_reader``) at a cut before the supersession still show
  the OLD header, after it only the new one; the current read shows the new one;
* the #1580 eraser (``pdp_eraser``) erases a superseded chain and the link goes
  with it (FK cascade).

Gated like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only, never
port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm -p 127.0.0.1:<port>:3306 -e MYSQL_ROOT_PASSWORD=<pw> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<pw>@127.0.0.1:<port>' pytest -m integration \
        tests/portfolio_db/test_activity_supersession_live_1607.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pymysql
import pytest
from portfolio_utils.portfolio_db import migrate_activity_supersession as mas
from portfolio_utils.portfolio_db.publish import activities as ap

from . import test_activity_publisher_live as al
from .test_activity_lifecycle_live import INS, _forget
from .test_ddl_live_smoke import (
    _exec,
    _offline,
    _rejected,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_publish_fence_live import control_for
from .test_read_api_as_known_at_live_1684 import _start_of, _svc
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration
ER_SIGNAL, ER_COLUMN = 1644, 1143
MOVED = date(2026, 11, 27)


def moved(prev, **kw):
    kw.setdefault("trade_date", MOVED)
    return al.fix(prev, header_change=True, **kw)


def chain(w: World, key: str = al.KEY_A) -> list[tuple]:
    """(id, status, trade_date, effective_revision_id) of every activity of key."""
    return list(
        _exec(
            w.admin(),
            "SELECT a.id, a.status, a.trade_date, a.effective_revision_id FROM"
            " activities a WHERE a.id IN (SELECT activity_id FROM"
            " activity_source_links WHERE source_key=%s) ORDER BY a.status='effective'",
            (key,),
        ).fetchall()
    )


def links(w: World) -> list[tuple]:
    return list(
        _exec(
            w.admin(),
            "SELECT old_activity_id, new_activity_id, retiring_revision_id,"
            " generation_id FROM activity_supersessions",
        ).fetchall()
    )


def supersede(w: World):
    r1 = al.row(w)
    first = al.publish(w, al.cand(w, [r1]))
    time.sleep(0.01)  # distinct interval starts
    r2 = moved(r1)
    res = al.publish(w, al.cand(w, [r2], "batch:2"))
    return r1, r2, first, res


def test_live_supersession_is_one_transaction_and_exactly_once(world: World):
    w = world
    _r1, r2, _first, res = supersede(w)
    assert res.outcome == ap.OUTCOME_PUBLISHED
    assert res.counts["superseded"] == 1
    (old_id, old_status, old_day, old_eff), (new_id, new_status, new_day, new_eff) = (
        chain(w)
    )
    assert (old_status, old_day) == ("superseded", date(2026, 11, 30))
    assert (new_status, new_day) == ("effective", MOVED)
    assert links(w) == [(old_id, new_id, old_eff, res.generation_id)]
    life = dict(
        _exec(
            w.admin(),
            "SELECT revision_id, lifecycle FROM activity_revision_lifecycles",
        ).fetchall()
    )
    assert (life[old_eff], life[new_eff]) == ("cancelled", "active")
    rev1 = _exec(
        w.admin(),
        "SELECT revision_no, supersedes_revision_id, content_sha256 FROM"
        " activity_revisions WHERE id=%s",
        (new_eff,),
    ).fetchone()
    assert rev1 == (1, None, r2.content_sha256)
    c2 = al.cand(w, [r2], "batch:2")
    approvals = {
        r2.lineage_key: _exec(
            w.admin(),
            "SELECT id FROM reconciliation_decisions WHERE candidate_ref=%s",
            (c2.revision_ref(r2),),
        ).fetchone()[0]
    }
    before = al.counts(w)
    again = al.publish(w, c2, approvals)
    assert again.outcome == ap.OUTCOME_REPLAYED and al.counts(w) == before
    # the live head takes the next correction
    r3 = al.fix(r2, amount=al.val("-1"), header_change=False)
    res3 = al.publish(w, al.cand(w, [r3], "batch:3"))
    assert res3.counts["corrected"] == 1
    assert _exec(
        w.admin(),
        "SELECT COUNT(*) FROM activity_revisions WHERE activity_id=%s",
        (new_id,),
    ).fetchone() == (2,)


def test_live_automatic_approval_never_supersedes(world: World):
    w = world
    r1 = al.row(w)
    al.publish(w, al.cand(w, [r1]))
    c = al.cand(w, [moved(r1)], "batch:2")
    pid = _uid()
    _exec(
        w.admin(),
        "INSERT INTO approval_policies (id, owner_id, resource, mode,"
        " effective_from, policy_epoch) VALUES"
        " (%s,%s,'activities','auto_within_tolerance',NOW(6),1)",
        (pid, w.owner),
    )
    approvals = al.approve(
        w, c, outcome="accepted", decided_by="auto_policy", policy=pid
    )
    with pytest.raises(ap.PublishRefused) as info:
        al.publish(w, c, approvals)
    assert info.value.code == "supersession_needs_owner"
    assert links(w) == []


def test_live_headers_stay_immutable_and_the_link_is_append_only(world: World):
    w = world
    supersede(w)
    (old_id, _s, _d, old_eff), (new_id, *_rest) = chain(w)
    pconn = w.publisher()
    try:
        # no UPDATE grant on any header column
        _rejected(
            pconn,
            "UPDATE activities SET trade_date=%s WHERE id=%s",
            (MOVED, old_id),
            code=(ER_COLUMN, 1142),
        )
        pconn.rollback()
    finally:
        pconn.close()
    admin = w.admin()
    for sql, args in (
        ("UPDATE activity_supersessions SET new_activity_id=%s", (old_id,)),
        ("DELETE FROM activity_supersessions", None),
        # forged: an effective activity is not retired by this revision
        (
            "INSERT INTO activity_supersessions (owner_id, old_activity_id,"
            " new_activity_id, retiring_revision_id, generation_id)"
            " SELECT owner_id, %s, %s, retiring_revision_id, generation_id"
            " FROM activity_supersessions",
            (new_id, old_id),
        ),
    ):
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(admin, sql, args)
        admin.rollback()
        assert info.value.args[0] == ER_SIGNAL, sql
    assert len(links(w)) == 1 and old_eff


def test_live_v2_lifecycle_guard_refuses_superseded_without_its_link(world: World):
    """A cancelled row on a 'superseded' activity needs its supersession row.

    The activity is 'superseded' but has NO ``activity_supersessions`` row; its
    revision is a published cancellation (predecessor, chain head, effective),
    so only the v2 status rule decides: it must refuse, and admit the same row
    once the status is the v1 one ('rejected').
    """
    w = world
    r1 = al.row(w)
    al.publish(w, al.cand(w, [r1]))
    cancel = al.fix(r1, lifecycle="cancelled")
    al.publish(w, al.cand(w, [cancel], "batch:2"))
    ((aid, status, _d, eff),) = chain(w)
    assert status == "rejected"
    _forget(w, [eff])  # as if no lifecycle row was written for it yet
    admin = w.admin()
    _exec(admin, "UPDATE activities SET status='superseded' WHERE id=%s", (aid,))
    assert links(w) == []
    pconn = w.publisher()
    try:
        msg = _rejected(
            pconn, INS, (eff, w.owner, "cancelled", "publisher"), code=ER_SIGNAL
        )
        pconn.rollback()
        assert msg == f"{mas.LIFECYCLES}: publisher row contradicts the status"
        _exec(admin, "UPDATE activities SET status='rejected' WHERE id=%s", (aid,))
        _exec(pconn, INS, (eff, w.owner, "cancelled", "publisher"))
        pconn.commit()
    finally:
        pconn.close()


def test_live_past_as_known_at_still_shows_the_old_header(world: World):
    w = world
    _r1, _r2, first, res = supersede(w)
    svc = _svc(w)
    before = _start_of(w, res.generation_id) - timedelta(microseconds=1)
    assert before >= _start_of(w, first.generation_id)
    old = svc.read_resource(
        w.owner,
        w.account,
        "activities",
        as_known_at=before.replace(tzinfo=timezone.utc),
    )
    assert [r["trade_date"] for r in old["data"]] == ["2026-11-30"]
    after = _start_of(w, res.generation_id)
    new = svc.read_resource(
        w.owner,
        w.account,
        "activities",
        as_known_at=after.replace(tzinfo=timezone.utc),
    )
    assert [r["trade_date"] for r in new["data"]] == [MOVED.isoformat()]
    current = svc.read_resource(w.owner, w.account, "activities")
    assert [r["trade_date"] for r in current["data"]] == [MOVED.isoformat()]


def test_live_erasure_takes_the_whole_chain_and_its_link(world: World):
    w = world
    supersede(w)
    assert len(links(w)) == 1
    out = _erase(w, control_for(w), _store(w))
    assert out
    assert links(w) == [] and chain(w) == []

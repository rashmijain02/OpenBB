"""Opt-in live test: erasure re-points kept revision links (#1673) on MySQL 8.4.

A shared activity (CSV and SnapTrade) whose middle revision is SnapTrade-only:
the kept CSV revision on top supersedes it, so the RESTRICT FK on
``supersedes_revision_id`` made the erasure fail with 1451. Now the eraser
re-points the link to the nearest surviving predecessor (NULL when none
survives), records it in ``erasure_revision_repoints`` and the tombstone's
counts, and leaves every other column of the kept revisions untouched.

Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback,
never port 3306, scratch schemas and users dropped). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db import (
    erasure as er,
    erasure_ledger as el,
    migrate_erasure_repoint as mr,
)

from . import (
    test_activity_publisher_live as al,
    test_snapshot_publisher_live as sl,
)
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _store
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

REFUSED = "activity_revisions is committed evidence"
LEDGER = "erasure_revision_repoints"
INSERT_REPOINT = (
    "INSERT INTO erasure_revision_repoints (id, owner_id, tombstone_id,"
    " activity_id, revision_id, from_revision_id, to_revision_id,"
    " repointed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,NOW(6))"
)


def _activity(w: World, day: str) -> str:
    aid = _uid()
    _exec(
        w.admin(),
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date) VALUES (%s,%s,%s,'buy',%s)",
        (aid, w.owner, w.account, day),
    )
    return aid


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _revision(w: World, activity: str, no: int, gen: str, sup, kind: str) -> str:
    rid = _uid()
    admin = w.admin()
    _exec(
        admin,
        "INSERT INTO activity_revisions (id, owner_id, activity_id, revision_no,"
        " valid_as_of, observed_at, original_type, amount, amount_state, currency,"
        " content_sha256, supersedes_revision_id, generation_id) VALUES"
        " (%s,%s,%s,%s,NOW(6),NOW(6),'BUY',%s,'value','USD',SHA2(%s,256),%s,%s)",
        (rid, w.owner, activity, no, 100 + no, rid, sup, gen),
    )
    _exec(
        admin,
        "INSERT INTO activity_source_links (owner_id, activity_id, revision_id,"
        " source_kind, source_key, link_state) VALUES (%s,%s,%s,%s,%s,'primary')",
        (w.owner, activity, rid, kind, f"{kind}:k:{rid}"),
    )
    return rid


def _effective(w: World, activity: str, rev: str) -> None:
    _exec(
        w.admin(),
        "UPDATE activities SET effective_revision_id=%s WHERE id=%s",
        (rev, activity),
    )


def _rows(w: World, ids) -> dict[str, dict]:
    cur = _exec(
        w.admin(),
        "SELECT * FROM activity_revisions WHERE id IN ("
        + ",".join(["%s"] * len(ids))
        + ")",
        tuple(ids),
    )
    names = [d[0] for d in cur.description]
    return {r[0]: dict(zip(names, r)) for r in cur.fetchall()}


def _erase(w: World, store) -> tuple[dict, dict]:
    control = control_for(w)
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    service = er.ErasureService(control, store, el.ledger_from_env())
    out = service.preview(w.owner, "snaptrade", "owner")
    res = service.confirm(
        w.owner,
        "snaptrade",
        "owner",
        out["preview_sha256"],
        out["confirm_token"],
        "erase",
    )
    return out["preview"], res


def _generations(w: World) -> tuple[str, str]:
    """Return a CSV generation (kept) and a SnapTrade one (erased)."""
    csv = w.publish(sl.cand(w, [sl.pos(w.inst[0], "1", "1")], source_kind="csv_import"))
    snap = w.publish(
        sl.cand(w, [sl.pos(w.inst[1], "2", "2")], as_of=sl.T0 + timedelta(days=1))
    )
    return csv.generation_id, snap.generation_id


def test_kept_revision_over_an_erased_middle_revision_is_repointed(world: World):
    w = world
    g_csv, g_snap = _generations(w)
    # A: csv r1 <- snaptrade-only r2 <- csv r3 (effective)
    a = _activity(w, "2026-11-02")
    a1 = _revision(w, a, 1, g_csv, None, "csv_import")
    a2 = _revision(w, a, 2, g_snap, a1, "snaptrade")
    a3 = _revision(w, a, 3, g_csv, a2, "csv_import")
    _effective(w, a, a3)
    # C: snaptrade-only r1 <- csv r2 (effective): no predecessor survives
    c = _activity(w, "2026-11-03")
    c1 = _revision(w, c, 1, g_snap, None, "snaptrade")
    c2 = _revision(w, c, 2, g_csv, c1, "csv_import")
    _effective(w, c, c2)
    kept = (a1, a3, c2)
    before = _rows(w, kept)
    store = _store(w)

    # the eraser cannot update a revision at all (the ledger trigger does)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    for sql, args in (
        (
            "UPDATE activity_revisions SET supersedes_revision_id=%s WHERE id=%s",
            (a1, a3),
        ),
        ("UPDATE activity_revisions SET amount=1 WHERE id=%s", (a3,)),
    ):
        _rejected(eraser, sql, args, code=(1142, 1143))
    _rejected(eraser, "DELETE FROM erasure_revision_repoints", code=1142)
    # a ledger row must skip only erasable revisions and reach its target
    for frm, to in ((a2, a3), (a2, None)):  # a3 is no predecessor; a1 survives
        assert LEDGER in _rejected(
            eraser,
            INSERT_REPOINT,
            (_uid(), w.owner, _uid(), a, a3, frm, to),
            code=1644,
        )
    eraser.close()
    # even the administrator: the ledger INSERT re-points and deletes what it
    # skips in one statement; nothing else may change the link
    admin = w.admin()
    admin.autocommit(False)
    try:  # rolled back (and closed) even when an assertion fails
        assert REFUSED in _rejected(
            admin,
            "UPDATE activity_revisions SET supersedes_revision_id=%s WHERE id=%s",
            (a1, a3),
            code=1644,
        )
        _exec(
            admin,
            "DELETE FROM activity_source_links WHERE revision_id=%s",
            (a2,),
        )
        _exec(admin, INSERT_REPOINT, (_uid(), w.owner, _uid(), a, a3, a2, a1))
        mid = _exec(
            admin,
            "SELECT id, supersedes_revision_id FROM activity_revisions"
            " WHERE id IN (%s,%s)",
            (a2, a3),
        ).fetchall()
        assert list(mid) == [(a3, a1)]  # a2 went with the re-point
        assert REFUSED in _rejected(
            admin,
            "UPDATE activity_revisions SET supersedes_revision_id=%s, amount=7"
            " WHERE id=%s",
            (None, a3),
            code=1644,
        )
    finally:
        admin.rollback()
        admin.close()

    preview, res = _erase(w, store)
    assert preview["derived"]["activity_revisions_repointed"] == 2
    assert res["status"] == "erased", res
    assert res["erased"]["activity_revisions_repointed"] == 2
    after = _rows(w, (*kept, a2, c1))
    assert set(after) == set(kept)  # the SnapTrade-only revisions are gone
    assert after[a3]["supersedes_revision_id"] == a1  # nearest survivor
    assert after[c2]["supersedes_revision_id"] is None  # none survives
    for rid in kept:  # every other column untouched, content hash included
        old = {k: v for k, v in before[rid].items() if k != "supersedes_revision_id"}
        new = {k: v for k, v in after[rid].items() if k != "supersedes_revision_id"}
        assert new == old
    assert after[a1]["supersedes_revision_id"] is None
    admin = w.admin()
    tomb_id, counts = _exec(
        admin, "SELECT id, erased_counts FROM erasure_tombstones"
    ).fetchone()
    assert json.loads(counts)["activity_revisions_repointed"] == 2
    ledger = _exec(
        admin,
        "SELECT tombstone_id, activity_id, revision_id, from_revision_id,"
        " to_revision_id FROM erasure_revision_repoints ORDER BY activity_id",
    ).fetchall()
    assert sorted(ledger) == sorted(
        [(tomb_id, a, a3, a2, a1), (tomb_id, c, c2, c1, None)]
    )
    eff = dict(_exec(admin, "SELECT id, effective_revision_id FROM activities"))
    assert eff == {a: a3, c: c2}
    # the ledger is append-only and the links stay frozen afterwards
    assert "append-only" in _rejected(
        admin, "UPDATE erasure_revision_repoints SET to_revision_id=NULL", code=1644
    )
    assert "append-only" in _rejected(
        admin, "DELETE FROM erasure_revision_repoints", code=1644
    )
    assert REFUSED in _rejected(
        admin,
        "UPDATE activity_revisions SET supersedes_revision_id=NULL WHERE id=%s",
        (a3,),
        code=1644,
    )
    admin.close()


def test_exclusive_activity_with_a_correction_chain_is_erased(world: World):
    """Erased revisions are deleted newest first, so a link between two of
    them never blocks the delete (one DELETE statement, InnoDB checks per row).
    """
    w = world
    for n in range(6):  # several chains, so the id order is not the chain order
        key = f"snaptrade:bind1:acct1:c{n}"
        r1 = al.row(w, key=key)
        assert al.publish(w, al.cand(w, [r1], ref=f"b:{n}:1")).outcome == "published"
        r2 = al.fix(r1, amount=al.val("-1500.30"))
        assert al.publish(w, al.cand(w, [r2], ref=f"b:{n}:2")).outcome == "published"
    assert w.count("activity_revisions") == 12
    _, res = _erase(w, _store(w))
    assert res["status"] == "erased", res
    assert w.count("activity_revisions") == 0 and w.count("activities") == 0
    assert "activity_revisions_repointed" not in res["erased"]
    assert w.count("erasure_revision_repoints") == 0


def test_forged_repoint_outside_an_erasure_never_leaves_the_skipped_revision(
    world: World,
):
    """#1673 security follow-up (F1): as pdp_eraser, with no erasure running,
    a ledger row with a made-up tombstone id for kept a3 re-pointing a2 -> a1
    was accepted, then the UPDATE; a2 stayed and a3 skipped it. Now the eraser
    has no UPDATE, and the ledger INSERT is refused while a2 still has its
    source link (the eraser deletes those first); a2 and the link stay.
    """
    w = world
    g_csv, g_snap = _generations(w)
    a = _activity(w, "2026-11-02")
    a1 = _revision(w, a, 1, g_csv, None, "csv_import")
    a2 = _revision(w, a, 2, g_snap, a1, "snaptrade")
    a3 = _revision(w, a, 3, g_csv, a2, "csv_import")
    _effective(w, a, a3)
    store = _store(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    eraser.autocommit(False)
    try:
        assert LEDGER in _rejected(
            eraser,
            INSERT_REPOINT,
            (_uid(), w.owner, "not-a-tombstone", a, a3, a2, a1),
            code=1644,
        )
        _rejected(
            eraser,
            "UPDATE activity_revisions SET supersedes_revision_id=%s"
            " WHERE id=%s AND supersedes_revision_id=%s",
            (a1, a3, a2),
            code=(1142, 1143),
        )
        eraser.commit()
    finally:
        eraser.close()
    after = _rows(w, (a1, a2, a3))
    assert set(after) == {a1, a2, a3}
    assert after[a3]["supersedes_revision_id"] == a2
    assert w.count("erasure_revision_repoints") == 0


def test_a_walk_past_the_depth_bound_signals_instead_of_3636(world: World):
    """F2: a chain longer than MAX_DEPTH + 1 erasable revisions is refused by
    the trigger's SIGNAL (1644), not by cte_max_recursion_depth (3636).
    """
    w = world
    _, g_snap = _generations(w)
    a = _activity(w, "2026-11-04")
    admin = w.admin()
    n = mr.MAX_DEPTH + 2
    ids = [_uid() for _ in range(n + 1)]
    _exec(
        admin,
        "INSERT INTO activity_revisions (id, owner_id, activity_id, revision_no,"
        " valid_as_of, observed_at, original_type, amount, amount_state, currency,"
        " content_sha256, supersedes_revision_id, generation_id) VALUES "
        + ",".join(
            ["(%s,%s,%s,%s,NOW(6),NOW(6),'BUY',1,'value','USD',SHA2(%s,256),%s,%s)"]
            * (n + 1)
        ),
        tuple(
            v
            for i, rid in enumerate(ids)
            for v in (rid, w.owner, a, i + 1, rid, ids[i - 1] if i else None, g_snap)
        ),
    )
    kept, top = ids[-1], ids[-2]  # n erasable revisions under the kept one
    assert LEDGER in _rejected(
        admin, INSERT_REPOINT, (_uid(), w.owner, _uid(), a, kept, top, None), code=1644
    )
    admin.close()

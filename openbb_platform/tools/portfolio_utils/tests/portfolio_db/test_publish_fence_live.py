"""Opt-in live test: FS-038 connector fence on MySQL 8.4 (#1579; AT-21, SC-011).

Drives the real :class:`ConnectorControl` over :class:`MySqlControlRepository`
as a user holding only ``pdp_owner_control``, and publishes through both
publishers (#1569 snapshots, #1570 activities) as a user holding only
``pdp_publisher`` (so the FS-038 column grants are exercised). Same gating as
``test_ddl_live_smoke.py``: a THROWAWAY loopback server, never port 3306,
scratch schemas dropped afterwards. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S106,D101,D102,D103,F401,F811

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db import connector_control as cc
from portfolio_utils.portfolio_db.connector_control_mysql import MySqlControlRepository
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    snapshots as sp,
)

from . import (
    test_activity_publisher_live as al,
    test_snapshot_publisher_live as sl,
)
from .test_ddl_live_smoke import (
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _owner,
    _rejected,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration


def control_for(w: World) -> cc.ConnectorControl:
    user = _user_for(w.admin(), w.s.cfg, w.s.tag, "owner_control")
    w.s.users.append(user[0])

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *user)
        conn.autocommit(False)
        return conn

    repo = MySqlControlRepository(connect=connect)
    repo.database = w.s.core_db  # scratch schema (the guard still checks it)
    return cc.ConnectorControl(repo, cc.InMemoryJobQueue())


class Snap:
    name = "snapshot"

    def __init__(self) -> None:
        self.n = 0

    def publish(self, w: World, epoch: int, fault=None):
        self.n += 1
        c = sl.cand(
            w,
            [sl.pos(w.inst[0], str(self.n), str(self.n))],
            as_of=sl.T0 + timedelta(days=self.n),
            epoch=epoch,
        )
        kw = {"fault": fault} if fault else {}
        return w.publish(c, **kw)

    def committed(self, w: World) -> int:
        return w.count("canonical_generations")


class Act:
    name = "activity"

    def __init__(self) -> None:
        self.n = 0

    def publish(self, w: World, epoch: int, fault=None):
        self.n += 1
        key = f"snaptrade:bind1:acct1:k{self.n:04d}"
        c = al.cand(w, [al.row(w, key=key)], ref=f"batch:{self.n}", epoch=epoch)
        kw = {"fault": fault} if fault else {}
        return al.publish(w, c, **kw)

    def committed(self, w: World) -> int:
        return w.count("activity_revisions")


@pytest.fixture(params=[Snap, Act], ids=lambda p: p.name)
def pub(request):
    return request.param()


def refused(fn: Callable[[], object]) -> str:
    with pytest.raises(sp.PublishRefused) as info:
        fn()
    return info.value.code


def test_pause_fences_stale_and_fresh_batches_then_resume(world: World, pub):
    w = world
    control = control_for(w)
    assert pub.publish(w, 1).outcome == "published"
    before = pub.committed(w)
    epoch = control.pause(w.owner, "snaptrade")
    assert epoch == 2
    # fetched before the pause: stale epoch
    assert refused(lambda: pub.publish(w, 1)) == "policy_epoch_changed"
    # stamped with the current epoch: still paused
    assert refused(lambda: pub.publish(w, epoch)) == "connector_paused"
    assert pub.committed(w) == before  # data kept, nothing new
    resumed = control.resume(w.owner, "snaptrade")
    assert pub.publish(w, resumed).outcome == "published"


def test_disconnect_fences_publication_and_keeps_history(world: World, pub):
    w = world
    control = control_for(w)
    assert pub.publish(w, 1).outcome == "published"
    before = pub.committed(w)
    epoch = control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    assert refused(lambda: pub.publish(w, 1)) == "policy_epoch_changed"
    assert refused(lambda: pub.publish(w, epoch)) == "connector_disconnected"
    assert pub.committed(w) == before  # history retained
    row = _exec(
        w.admin(),
        "SELECT state, secret_ref, disconnected_at IS NOT NULL FROM"
        " connector_bindings WHERE id=%s",
        (w.binding,),
    ).fetchone()
    assert row == ("disconnected", f"{cc.LOCKED_SECRET_PREFIX}synthetic-key-ref", 1)
    repo = control.repo
    assert repo.binding_secret_ref(w.owner, w.binding).startswith("locked:")
    events = _exec(
        w.admin(),
        "SELECT `event`, outcome_class FROM connector_lifecycle_events"
        " WHERE binding_id=%s",
        (w.binding,),
    ).fetchall()
    assert events == (("disconnect", "local_disconnect"),)
    active = _exec(
        w.admin(),
        "SELECT COUNT(*) FROM consent_policies WHERE owner_id=%s"
        " AND revoked_at IS NULL",
        (w.owner,),
    ).fetchone()[0]
    assert active == 0


def test_revoked_consent_fences_even_a_ready_binding(world: World, pub):
    w = world
    control = control_for(w)
    epoch = control.revoke_consent(w.owner, "snaptrade")
    assert refused(lambda: pub.publish(w, epoch)) == "connector_not_ready"
    # A ready binding whose consent row is revoked out of band is still fenced.
    _exec(
        w.admin(),
        "UPDATE connector_bindings SET state='ready' WHERE id=%s",
        (w.binding,),
    )
    assert refused(lambda: pub.publish(w, epoch)) == "consent_revoked"
    assert pub.committed(w) == 0


def test_pause_racing_a_pending_commit_waits_then_fences(world: World, pub):
    """AT-21: a pause during an open publish waits for it, then fences the next."""
    w = world
    control = control_for(w)
    done: list[int] = []
    started = threading.Event()
    waited: list[bool] = []

    def pause() -> None:
        started.set()
        done.append(control.pause(w.owner, "snaptrade"))

    worker = threading.Thread(target=pause)

    def fault(stage: str) -> None:
        if stage == "before_commit":
            worker.start()
            started.wait(5)
            time.sleep(0.5)
            waited.append(worker.is_alive())  # blocked on the epoch lock

    assert pub.publish(w, 1, fault=fault).outcome == "published"
    worker.join(30)
    assert waited == [True]
    assert done == [2]
    assert refused(lambda: pub.publish(w, 1)) == "policy_epoch_changed"
    assert refused(lambda: pub.publish(w, 2)) == "connector_paused"
    assert pub.committed(w) >= 1


def test_csv_source_is_not_fenced_by_a_disconnected_connector(world: World):
    """AT-25: CSV publication is untouched by the SnapTrade lifecycle."""
    w = world
    control = control_for(w)
    epoch = control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    c = sl.cand(w, [sl.pos(w.inst[0], "1", "1")], epoch=epoch, source_kind="csv_import")
    assert w.publish(c).outcome == sp.OUTCOME_PUBLISHED


def test_reconnect_lifecycle_and_state_compare_and_set(world: World):
    """Disconnect, re-consent, reconnect to verifying, then CAS to ready/review."""
    from portfolio_utils.portfolio_db.connector_continuity import ContinuityResult

    w = world
    control = control_for(w)
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    control.approve_consent(w.owner, "snaptrade", "v2", ["accounts", "positions"])
    with pytest.raises(cc.ControlError):  # the locked (old) name is refused
        control.reconnect(w.owner, "snaptrade", secret_ref="synthetic-key-ref")
    epoch = control.reconnect(w.owner, "snaptrade", secret_ref="synthetic-key-ref-2")
    state = "SELECT state, secret_ref FROM connector_bindings WHERE id=%s"
    assert _exec(w.admin(), state, (w.binding,)).fetchone() == (
        "verifying",
        "synthetic-key-ref-2",
    )
    pub = Snap()
    assert refused(lambda: pub.publish(w, epoch)) == "connector_not_ready"
    # a pause lands after the verifier read "verifying": the CAS refuses
    control.pause_check = control.repo.binding(w.owner, "snaptrade")
    _exec(
        w.admin(),
        "UPDATE connector_bindings SET state='paused' WHERE id=%s",
        (w.binding,),
    )
    real = control.repo.binding
    control.repo.binding = lambda *_a: control.pause_check
    ok = ContinuityResult(True, (), 1, 1, 0)
    with pytest.raises(cc.ControlError):
        control.complete_reconnect(w.owner, "snaptrade", w.binding, ok, epoch)
    assert _exec(w.admin(), state, (w.binding,)).fetchone()[0] == "paused"
    control.repo.binding = real
    _exec(
        w.admin(),
        "UPDATE connector_bindings SET state='verifying' WHERE id=%s",
        (w.binding,),
    )
    with pytest.raises(cc.ControlError):  # a stale attempt's epoch is refused
        control.complete_reconnect(w.owner, "snaptrade", w.binding, ok, epoch - 1)
    ready = control.complete_reconnect(w.owner, "snaptrade", w.binding, ok, epoch)
    assert _exec(w.admin(), state, (w.binding,)).fetchone()[0] == "ready"
    assert pub.publish(w, ready).outcome == "published"


def test_expired_consent_is_fenced(world: World, pub):
    """Consent older than 365 days blocks publication (publisher grants only)."""
    w = world
    _exec(
        w.admin(),
        "UPDATE consent_policies SET approved_at = NOW(6) - INTERVAL 366 DAY"
        " WHERE owner_id=%s",
        (w.owner,),
    )
    assert refused(lambda: pub.publish(w, 1)) == "consent_expired"
    assert pub.committed(w) == 0


# ---- #1630: source-link fence and the locked secret_ref trigger -------------


def _close_links(w: World, kind: str) -> None:
    _exec(
        w.admin(),
        "UPDATE account_source_links SET effective_to = NOW(6),"
        " link_state = 'superseded', active_marker = NULL"
        " WHERE owner_id=%s AND account_id=%s AND source_kind=%s",
        (w.owner, w.account, kind),
    )


def test_candidate_without_a_matching_source_link_is_fenced(world: World, pub):
    """A ready connector cannot publish into an account linked to another source."""
    w = world
    _close_links(w, "snaptrade")
    w.link(w.account, "csv_legacy")
    assert refused(lambda: pub.publish(w, 1)) == "source_kind_mismatch"
    _close_links(w, "csv_legacy")
    assert refused(lambda: pub.publish(w, 1)) == "source_link_missing"
    assert pub.committed(w) == 0
    # an open but excluded SnapTrade link does not count
    _exec(
        w.admin(),
        "INSERT INTO account_source_links (id, owner_id, account_id, source_kind,"
        " binding_id, source_key, link_state, effective_from, active_marker)"
        " VALUES (UUID(),%s,%s,'snaptrade',%s,'snaptrade:excluded','excluded',"
        "NOW(6),1)",
        (w.owner, w.account, w.binding),
    )
    assert refused(lambda: pub.publish(w, 1)) == "source_link_missing"
    # an included SnapTrade link of another account of the same owner does not count
    hh = _household(w.admin(), w.s.core_db, w.owner, "h-other")
    w.link(_account(w.admin(), w.s.core_db, w.owner, hh, "Other ...0009"))
    assert refused(lambda: pub.publish(w, 1)) == "source_link_missing"
    assert pub.committed(w) == 0
    w.link(w.account, "csv_legacy")  # a kept legacy link next to SnapTrade is fine
    w.link(w.account)
    assert pub.publish(w, 1).outcome == "published"


def _owner_control_conn(control: cc.ConnectorControl):
    """Open a raw autocommit connection as the pdp_owner_control-only user."""
    conn = control.repo._connect(None)  # pylint: disable=protected-access
    conn.autocommit(True)
    return conn


SET_REF = "UPDATE connector_bindings SET secret_ref=%s WHERE id=%s"


def test_owner_control_cannot_reset_a_locked_secret_ref(world: World):
    """Direct SQL as pdp_owner_control cannot undo the disconnect's lock."""
    w = world
    control = control_for(w)
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    conn = _owner_control_conn(control)
    try:
        msg = _rejected(conn, SET_REF, ("synthetic-key-ref", w.binding), code=1644)
        assert "synthetic-key-ref" not in msg
        ref = "SELECT secret_ref FROM connector_bindings WHERE id=%s"
        assert _exec(w.admin(), ref, (w.binding,)).fetchone()[0] == (
            f"{cc.LOCKED_SECRET_PREFIX}synthetic-key-ref"
        )
        # other columns of a locked row still update (pause/resume, reconnect)
        _exec(
            conn,
            "UPDATE connector_bindings SET state='disabled' WHERE id=%s",
            (w.binding,),
        )
        # a 64-character locked name (the app truncates) refuses its extensions
        long = "k" * 64
        _exec(w.admin(), SET_REF, (f"{cc.LOCKED_SECRET_PREFIX}{long}", w.binding))
        _rejected(conn, SET_REF, (long, w.binding), code=1644)
        _rejected(conn, SET_REF, (long + "-tail", w.binding), code=1644)
        # a genuinely new name is accepted
        _exec(conn, SET_REF, ("synthetic-key-ref-2", w.binding))
        assert _exec(w.admin(), ref, (w.binding,)).fetchone()[0] == (
            "synthetic-key-ref-2"
        )
        # the app refuses a case-only variant before the trigger would
        _exec(w.admin(), SET_REF, ("locked:synthetic-key-ref-2", w.binding))
        _exec(
            w.admin(),
            "UPDATE connector_bindings SET state='disconnected' WHERE id=%s",
            (w.binding,),
        )
        control.approve_consent(w.owner, "snaptrade", "v2", ["accounts"])
        with pytest.raises(cc.ControlError) as exc:
            control.reconnect(w.owner, "snaptrade", secret_ref="SYNTHETIC-KEY-REF-2")
        assert str(exc.value) == "a new secret reference is required"
        _rejected(conn, SET_REF, ("SYNTHETIC-KEY-REF-2", w.binding), code=1644)
        _exec(conn, SET_REF, ("synthetic-key-ref-3", w.binding))
        # an unlocked ref is not fenced: its own tail is a valid new name
        tail = "synthetic-key-ref-3"[len(cc.LOCKED_SECRET_PREFIX) :]
        _exec(conn, SET_REF, (tail, w.binding))
    finally:
        conn.close()


INSERT_BINDING = (
    "INSERT INTO connector_bindings (id, owner_id, provider, secret_ref, state)"
    " VALUES (UUID(), %s, %s, %s, 'disconnected')"
)


def test_owner_control_cannot_insert_a_binding_with_a_locked_ref(world: World):
    """#1630: a new row cannot reuse the ref a disconnect locked (same owner).

    Since #1678 ``pdp_owner_control`` has no INSERT on ``connector_bindings``
    at all (1142); the trigger still refuses a locked ref for every inserter,
    so it is exercised as the scratch admin.
    """
    w = world
    control = control_for(w)
    control.disconnect(w.owner, "snaptrade", confirm="disconnect")
    conn = _owner_control_conn(control)
    try:
        _rejected(
            conn,
            INSERT_BINDING,
            (w.owner, "snaptrade", "synthetic-key-ref-new"),
            code=1142,
        )
    finally:
        conn.close()
    admin = w.admin()
    try:
        for name in ("synthetic-key-ref", "Synthetic-Key-Ref"):
            msg = _rejected(
                admin, INSERT_BINDING, (w.owner, "snaptrade", name), code=1644
            )
            assert "synthetic" not in msg.lower()
        long = "k" * 64
        _exec(
            admin,
            INSERT_BINDING,
            (w.owner, "snaptrade", f"{cc.LOCKED_SECRET_PREFIX}{long}"),
        )
        _rejected(admin, INSERT_BINDING, (w.owner, "snaptrade", long + "-x"), code=1644)
        # a new name, or another owner's locked ref, is fine
        _exec(admin, INSERT_BINDING, (w.owner, "snaptrade", "synthetic-key-ref-new"))
        other = _owner(admin, w.s.core_db, f"o2{w.s.tag}")
        _exec(admin, INSERT_BINDING, (other, "snaptrade", "synthetic-key-ref"))
    finally:
        admin.close()

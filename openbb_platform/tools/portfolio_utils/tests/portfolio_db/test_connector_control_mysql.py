"""MySQL control repository (#1558): fake-cursor tests only, never a server."""

# ruff: noqa: D101, D102, D103, S106

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db import connector_control as cc
from portfolio_utils.portfolio_db._migrate import TargetMismatch, TargetRefused
from portfolio_utils.portfolio_db.connector_control_mysql import MySqlControlRepository

OWNER = "00000000-0000-4000-8000-00000000000a"
CANARY = "canary-'; DROP TABLE x; --"
AT = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self._row = None

    @property
    def rowcount(self) -> int:
        return self.conn.rowcount

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.conn.log.append((sql, tuple(params)))
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("boom")
        if sql == "SELECT DATABASE()":
            self._row = (self.conn.database,)
        else:
            self._row = self.conn.rows.pop(0) if self.conn.rows else None

    def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, database="openbb_portfolio", rows=None, fail_on=None) -> None:
        self.database = database
        self.rows = list(rows or [])
        self.fail_on = fail_on
        self.rowcount = 1
        self.log: list[tuple[str, tuple]] = []
        self.committed = self.rolled_back = self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def repo_with(conn: FakeConn) -> MySqlControlRepository:
    targets: list[str] = []

    def connect(db: str) -> FakeConn:
        targets.append(db)
        return conn

    repo = MySqlControlRepository(connect=connect)
    repo.targets = targets  # type: ignore[attr-defined]
    return repo


@pytest.mark.parametrize(
    "name", ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache", "x"]
)
def test_only_openbb_portfolio_is_a_target(name) -> None:
    with pytest.raises(TargetRefused):
        MySqlControlRepository(connect=lambda db: None, database=name)


def test_wrong_connected_database_is_refused() -> None:
    conn = FakeConn(database="openbb_fmp_cache_test")
    with pytest.raises(TargetMismatch):
        repo_with(conn).current_epoch(OWNER)
    assert conn.closed
    assert len(conn.log) == 1


def test_reads_are_parameterised() -> None:
    conn = FakeConn(rows=[("b1", CANARY, "snaptrade", "ready"), (7,), None])
    repo = repo_with(conn)
    assert repo.binding(CANARY, "snaptrade") == cc.Binding(
        "b1", CANARY, "snaptrade", "ready"
    )
    assert repo.current_epoch(CANARY) == 7
    assert repo.active_consent(CANARY, "snaptrade") is None
    assert repo.targets == ["openbb_portfolio"] * 3
    for sql, params in conn.log:
        assert CANARY not in sql
    assert all(CANARY in p for s, p in conn.log if s != "SELECT DATABASE()")


def test_active_consent_maps_row() -> None:
    naive = AT.replace(tzinfo=None)
    row = ("c1", OWNER, "snaptrade", "v1", '["positions"]', naive, None, None, "m")
    repo = repo_with(FakeConn(rows=[row]))
    rec = repo.active_consent(OWNER, "snaptrade")
    assert rec.approved_resources == ("positions",)
    assert rec.approved_at == AT
    sql = repo._connect("x").log[-1][0]  # pylint: disable=protected-access
    assert "revoked_at IS NULL" in sql


def test_commit_change_is_one_transaction_and_bumps_epoch() -> None:
    conn = FakeConn(rows=[(4,)])
    consent = cc.ConsentRecord(
        "c2", OWNER, "snaptrade", "v2", ("positions",), AT, gate_ref=CANARY[:16]
    )
    change = cc.PolicyChange(
        owner_id=OWNER,
        provider="snaptrade",
        reason_class="consent_approved",
        at=AT,
        new_consent=consent,
        revoke_active_consent=True,
        binding_id="b1",
        binding_state="ready",
        lifecycle=cc.LifecycleEvent(OWNER, "b1", "pause", "owner", AT, "ok"),
    )
    assert repo_with(conn).commit_change(change) == 5
    assert conn.committed and not conn.rolled_back and conn.closed
    sqls = [s for s, _ in conn.log]
    assert "FOR UPDATE" in sqls[1]
    assert sqls[2].startswith("UPDATE consent_policies SET revoked_at")
    assert sqls[3].startswith("INSERT INTO consent_policies")
    assert sqls[4].startswith("UPDATE connector_bindings")
    assert sqls[5].startswith("INSERT INTO connector_lifecycle_events")
    assert sqls[6].startswith("INSERT INTO policy_epochs")
    assert conn.log[6][1] == (OWNER, 5, AT.replace(tzinfo=None), "consent_approved")
    assert all("%s" in s for s in sqls[1:])
    assert not any(CANARY[:16] in s for s in sqls)


def test_commit_change_rolls_back_on_error() -> None:
    conn = FakeConn(rows=[(0,)], fail_on="INSERT INTO policy_epochs")
    change = cc.PolicyChange(OWNER, "snaptrade", "paused", AT)
    with pytest.raises(RuntimeError):
        repo_with(conn).commit_change(change)
    assert conn.rolled_back and not conn.committed and conn.closed


def test_mysql_repo_drives_the_gate() -> None:
    naive = AT.replace(tzinfo=None)
    rows = [
        (2,),  # gate_snapshot reads the epoch first
        ("b1", OWNER, "snaptrade", "ready"),
        ("c1", OWNER, "snaptrade", "v1", '["positions"]', naive, None, None, "m"),
    ]
    ctl = cc.ConnectorControl(repo_with(FakeConn(rows=rows)), cc.InMemoryJobQueue())
    ctl.clock = lambda: AT
    gate = ctl.gate(OWNER, "snaptrade")
    assert gate.allowed and gate.epoch == 2


def test_gate_snapshot_is_one_locking_transaction() -> None:
    naive = AT.replace(tzinfo=None)
    rows = [
        (3,),
        ("b1", OWNER, "snaptrade", "ready"),
        ("c1", OWNER, "snaptrade", "v1", '["positions"]', naive, None, None, "m"),
    ]
    conn = FakeConn(rows=rows)
    repo = repo_with(conn)
    snap = repo.gate_snapshot(OWNER, "snaptrade")
    assert snap.epoch == 3
    assert snap.binding == cc.Binding("b1", OWNER, "snaptrade", "ready")
    assert snap.consent.id == "c1"
    assert repo.targets == ["openbb_portfolio"]  # one connection
    sqls = [s for s, _ in conn.log]
    # the epoch is read first, under a lock that commit_change's FOR UPDATE
    # waits on, so no control change can commit until the snapshot ends
    assert sqls[1].startswith("SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs")
    assert sqls[1].endswith("FOR SHARE")
    assert "connector_bindings" in sqls[2] and "consent_policies" in sqls[3]
    assert conn.committed and conn.closed


def test_gate_snapshot_rolls_back_on_error() -> None:
    conn = FakeConn(rows=[(1,)], fail_on="connector_bindings")
    with pytest.raises(RuntimeError):
        repo_with(conn).gate_snapshot(OWNER, "snaptrade")
    assert conn.rolled_back and not conn.committed and conn.closed


def test_request_sync_stamps_the_snapshot_epoch() -> None:
    naive = AT.replace(tzinfo=None)
    rows = [
        (6,),
        ("b1", OWNER, "snaptrade", "ready"),
        ("c1", OWNER, "snaptrade", "v1", '["positions"]', naive, None, None, "m"),
        (7,),  # a later, separate epoch read would see a concurrent change
    ]
    ctl = cc.ConnectorControl(repo_with(FakeConn(rows=rows)), cc.InMemoryJobQueue())
    ctl.clock = lambda: AT
    assert ctl.request_sync(OWNER, "snaptrade", ("positions",)).policy_epoch == 6


def test_disconnect_change_locks_secret_ref_and_stamps_disconnected_at() -> None:
    """FS-038 #1579: one transaction, parameterised, never the secret value."""
    conn = FakeConn(rows=[(7,)])
    change = cc.PolicyChange(
        owner_id=OWNER,
        provider="snaptrade",
        reason_class="disconnected",
        at=AT,
        revoke_active_consent=True,
        binding_id="b1",
        binding_state="disconnected",
        binding_secret_ref="locked:b1",
        binding_disconnected=True,
        lifecycle=cc.LifecycleEvent(
            OWNER, "b1", "disconnect", "owner", AT, "local_disconnect"
        ),
    )
    assert repo_with(conn).commit_change(change) == 8
    assert conn.committed and not conn.rolled_back
    log = dict(conn.log[1:])
    sqls = [s for s, _ in conn.log]
    ref = next(s for s in sqls if "SET secret_ref" in s)
    assert log[ref] == ("locked:b1", "b1", OWNER)
    stamp = next(s for s in sqls if "SET disconnected_at" in s)
    assert log[stamp] == (AT.replace(tzinfo=None), "b1", OWNER)
    assert sqls.index(ref) < sqls.index(sqls[-1])  # before the epoch insert
    assert sqls[-1].startswith("INSERT INTO policy_epochs")


def test_plain_state_change_does_not_touch_secret_ref() -> None:
    conn = FakeConn(rows=[(1,)])
    change = cc.PolicyChange(
        OWNER, "snaptrade", "paused", AT, binding_id="b1", binding_state="paused"
    )
    repo_with(conn).commit_change(change)
    sqls = [s for s, _ in conn.log]
    assert not any("secret_ref" in s or "disconnected_at" in s for s in sqls)


def test_expected_state_is_a_compare_and_set_in_the_transaction() -> None:
    conn = FakeConn(rows=[(3,)])
    conn.rowcount = 0  # the binding moved (paused) before this commit
    change = cc.PolicyChange(
        OWNER,
        "snaptrade",
        "continuity_ok",
        AT,
        binding_id="b1",
        binding_state="ready",
        binding_expected_state="verifying",
    )
    with pytest.raises(cc.ControlError):
        repo_with(conn).commit_change(change)
    assert conn.rolled_back and not conn.committed
    upd = next(s for s, p in conn.log if s.startswith("UPDATE connector_bindings"))
    assert "AND state = %s" in upd


def test_expected_epoch_is_checked_under_the_epoch_lock() -> None:
    conn = FakeConn(rows=[(5,)])  # current epoch 5; the change expects 4
    change = cc.PolicyChange(OWNER, "snaptrade", "continuity_ok", AT, expected_epoch=4)
    with pytest.raises(cc.ControlError):
        repo_with(conn).commit_change(change)
    assert conn.rolled_back and not conn.committed
    assert not any(s.startswith("INSERT") for s, _ in conn.log)


def test_consent_record_for_reads_one_row_by_key_revoked_included() -> None:
    row = (
        "rec-1",
        OWNER,
        "snaptrade",
        "g0-v",
        '["positions"]',
        datetime(2026, 12, 1, 12, 0),
        datetime(2026, 12, 2, 12, 0),
        "G0",
        "personal_key_read_only",
    )
    conn = FakeConn(rows=[row])
    record = repo_with(conn).consent_record_for(OWNER, "snaptrade", CANARY)
    sql, params = conn.log[-1]
    assert params == (OWNER, "snaptrade", CANARY)  # parameterised
    assert CANARY not in sql
    assert "owner_id = %s AND provider = %s AND policy_version = %s" in sql
    assert "revoked_at IS NULL" not in sql
    assert record is not None and record.id == "rec-1"
    assert record.gate_ref == "G0" and record.policy_version == "g0-v"
    assert record.revoked_at == datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    assert conn.closed


def test_consent_record_for_missing_row_is_none() -> None:
    repo = repo_with(FakeConn(rows=[]))
    assert repo.consent_record_for(OWNER, "snaptrade", "nope") is None

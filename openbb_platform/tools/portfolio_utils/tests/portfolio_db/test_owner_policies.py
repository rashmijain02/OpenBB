"""Unit tests: owner create/revoke of auto-publish policy versions (#1578).

Synthetic data only; a fake connection dispatches on the module's SQL constants.
"""

# ruff: noqa: S101,D101,D102,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db.policy import (
    auto_publish as ap,
    owner_policies as op,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp

OWNER = str(uuid.UUID(int=1))
A1 = str(uuid.UUID(int=2))
A2 = str(uuid.UUID(int=3))
CONSENT = str(uuid.UUID(int=4))
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ON = {ap.ENABLE_ENV: "1"}


def schema(resource: str) -> tuple[str, str]:
    return ("fs-024/1", f"norm-{resource}/1")


class DB:
    def __init__(self) -> None:
        self.epoch = 3
        self.consents = [
            (CONSENT, json.dumps(["accounts", "transactions", "positions"]))
        ]
        self.linked = {A1, A2}
        self.policies: list[dict] = []
        self.epochs: list[tuple] = []
        self.commits = 0
        self.log: list[str] = []


class Cur:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.out: list = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        db, w = self.conn.db, self.conn.work
        db.log.append(sql)
        self.out, self.rowcount = [], 0
        if sql == sp.SQL_DATABASE:
            self.out = [("openbb_portfolio",)]
        elif sql == sp.SQL_SQL_MODE:
            self.out = [("STRICT_TRANS_TABLES",)]
        elif sql in (op.SQL_LOCK_EPOCH, op.SQL_EPOCH):
            self.out = [(w["epoch"],)]
        elif sql == op.SQL_CONSENTS:
            self.out = list(db.consents)
        elif sql == op.SQL_ACCOUNT_LINKED:
            self.out = [(1 if params[1] in db.linked else 0,)]
        elif sql == op.SQL_SUPERSEDE:
            at, reason, _o, account, resource = params
            for p in w["policies"]:
                if (
                    (p["account"], p["resource"]) == (account, resource)
                    and p["mode"] in ap.AUTO_MODES
                    and p["end"] is None
                ):
                    p.update(end=at, reason=reason)
                    self.rowcount += 1
        elif sql == op.SQL_INSERT_POLICY:
            pid, _o, account, resource, mode, tol, start, epoch = params
            w["policies"].append(
                {
                    "id": pid,
                    "account": account,
                    "resource": resource,
                    "mode": mode,
                    "tolerance": tol,
                    "start": start,
                    "end": None,
                    "reason": None,
                    "epoch": epoch,
                }
            )
        elif sql in (op.SQL_REVOKE_VERSION, op.SQL_REVOKE_ALL):
            at, reason, _o, *ver = params
            for p in w["policies"]:
                if p["end"] is None and (not ver or p["epoch"] == ver[0]):
                    p.update(end=at, reason=reason)
                    self.rowcount += 1
        elif sql == op.SQL_INSERT_EPOCH:
            w["epoch"] = params[1]
            w["epochs"].append(params)

    def fetchall(self):
        return list(self.out)

    def fetchone(self):
        return self.out[0] if self.out else None


class Conn:
    def __init__(self, db: DB) -> None:
        self.db = db
        self.work = self._snapshot()

    def _snapshot(self):
        return {
            "epoch": self.db.epoch,
            "policies": [dict(p) for p in self.db.policies],
            "epochs": list(self.db.epochs),
        }

    def cursor(self):
        return Cur(self)

    def begin(self):
        self.work = self._snapshot()

    def commit(self):
        self.db.epoch = self.work["epoch"]
        self.db.policies = self.work["policies"]
        self.db.epochs = self.work["epochs"]
        self.db.commits += 1

    def rollback(self):
        self.work = self._snapshot()


def req(**kw) -> op.CreateRequest:
    base = {
        "owner_id": OWNER,
        "accounts": (A1,),
        "resources": ("activities", "positions"),
        "expected_epoch": 3,
    }
    base.update(kw)
    return op.CreateRequest(**base)


def create(db, r=None, env=ON, apply=True):
    return op.create_policy_version(
        Conn(db), r or req(), apply=apply, now=lambda: NOW, env=env, schema=schema
    )


def test_create_is_refused_while_auto_publish_is_off():
    db = DB()
    with pytest.raises(op.PolicyRefused) as err:
        create(db, env={})
    assert err.value.code == "auto_publish_disabled"
    assert db.log == [] and db.policies == []


def test_create_binds_explicit_accounts_resources_and_bumps_the_epoch():
    db = DB()
    out = create(db, req(include_source_cancellations=True))
    assert out.policy_epoch == 4 and len(out.policy_ids) == 3
    assert db.epoch == 4 and db.epochs[-1][3] == op.REASON_CREATED
    scopes = {(p["account"], p["resource"], p["mode"]) for p in db.policies}
    assert scopes == {
        (A1, "activities", ap.TOLERANCE_MODE),
        (A1, "activities", ap.CANCEL_MODE),
        (A1, "positions", ap.TOLERANCE_MODE),
    }
    for p in db.policies:
        assert p["epoch"] == 4
        b = ap.PolicyBinding.from_json(p["tolerance"])
        assert b is not None and b.consent_policy_id == CONSENT
        assert b.normalizer_version == f"norm-{p['resource']}/1"
        assert (b.pause_at_rows, b.pause_at_corrections) == (1000, 1)


def test_new_version_supersedes_the_open_row_of_the_same_scope():
    db = DB()
    create(db, req(resources=("activities",)))
    out = create(db, req(resources=("activities",), expected_epoch=4))
    assert out.ended == 1
    old, new = db.policies
    assert old["reason"] == ap.ENDED_SUPERSEDED and new["end"] is None


def test_new_version_without_cancellations_ends_the_old_cancellation_row(
    monkeypatch,
):
    # F1: v1 binds activities with source cancellations, v2 without; v2 must end
    # v1's cancellation row too, or the gate would still pass it to the persister.
    # the statement itself ends every auto mode of the scope (the fake trusts it)
    assert "mode = %s" not in op.SQL_SUPERSEDE
    assert f"mode IN {op._MODES_SQL}" in op.SQL_SUPERSEDE  # pylint: disable=W0212
    db = DB()
    create(db, req(resources=("activities",), include_source_cancellations=True))
    out = create(db, req(resources=("activities",), expected_epoch=4))
    assert out.ended == 2
    open_rows = [p for p in db.policies if p["end"] is None]
    assert [(p["mode"], p["epoch"]) for p in open_rows] == [(ap.TOLERANCE_MODE, 5)]
    cancel = [p for p in db.policies if p["mode"] == ap.CANCEL_MODE]
    assert [p["reason"] for p in cancel] == [ap.ENDED_SUPERSEDED]
    # the gate, fed the rows that are still open, binds no cancellation policy
    from . import test_auto_publish_policy as gt

    calls: list[dict] = []

    def fake(_conn, _result, _evidence, _cand, **kw):
        calls.append(kw)
        return gt.dp.PersistReport(kw["apply"], {}, {}, {})

    monkeypatch.setattr(gt.dp, "persist_activity_decisions", fake)
    gdb = gt.DB()
    for p in open_rows:
        gdb.add(p["id"], mode=p["mode"], account=p["account"])
    assert gt.gate(gdb).route == ap.ROUTE_AUTO
    assert calls[0]["approval_policy_id"] == open_rows[0]["id"]
    assert calls[0]["cancellation_policy_id"] is None


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda db: None, "policy_epoch_changed"),
        (lambda db: setattr(db, "consents", []), "consent_not_active"),
        (
            lambda db: setattr(db, "consents", db.consents * 2),
            "consent_not_active",
        ),
        (
            lambda db: setattr(db, "consents", [(CONSENT, '["positions"]')]),
            "resource_not_consented",
        ),
        (lambda db: setattr(db, "linked", {A2}), "account_not_included"),
    ],
)
def test_create_refusals_write_nothing(mutate, code):
    db = DB()
    mutate(db)
    r = req(expected_epoch=2) if code == "policy_epoch_changed" else req()
    with pytest.raises(op.PolicyRefused) as err:
        create(db, r)
    assert err.value.code == code
    assert db.policies == [] and db.epoch == 3 and db.commits == 0


@pytest.mark.parametrize(
    "kw,code",
    [
        ({"accounts": ()}, "invalid_accounts"),
        ({"accounts": ("acct-1",)}, "invalid_accounts"),
        ({"accounts": (A1, A1)}, "invalid_accounts"),
        ({"accounts": (str(uuid.UUID(int=0xABCDEF)).upper(),)}, "invalid_accounts"),
        ({"resources": ("orders",)}, "invalid_resources"),
        ({"resources": ()}, "invalid_resources"),
        (
            {"resources": ("positions",), "include_source_cancellations": True},
            "cancellations_need_activities",
        ),
        ({"expected_epoch": -1}, "invalid_epoch"),
        ({"pause_at_rows": 0}, "invalid_limit"),
        ({"pause_at_corrections": True}, "invalid_limit"),
    ],
)
def test_validation(kw, code):
    with pytest.raises(op.PolicyRefused) as err:
        op.validate(replace(req(), **kw))
    assert err.value.code == code


def test_revoke_ends_the_version_and_bumps_the_epoch():
    db = DB()
    create(db, req(accounts=(A1,), resources=("activities",)))
    create(db, req(accounts=(A2,), resources=("activities",), expected_epoch=4))
    out = op.revoke_policy_version(Conn(db), OWNER, 4, apply=True, now=lambda: NOW)
    assert (out.ended, out.policy_epoch) == (1, 6)
    by_account = {p["account"]: p for p in db.policies}
    assert by_account[A1]["reason"] == ap.ENDED_REVOKED
    assert by_account[A2]["end"] is None
    assert db.epochs[-1][3] == op.REASON_REVOKED


def test_revoke_all_works_even_when_auto_publish_is_off():
    db = DB()
    create(db)
    out = op.revoke_policy_version(Conn(db), OWNER, None, apply=True, now=lambda: NOW)
    assert out.ended == 2 and all(p["end"] for p in db.policies)


def test_revoke_with_nothing_open_writes_no_epoch():
    db = DB()
    with pytest.raises(op.PolicyRefused) as err:
        op.revoke_policy_version(Conn(db), OWNER, 9, apply=True, now=lambda: NOW)
    assert err.value.code == "nothing_to_revoke" and db.epoch == 3


def test_dry_run_writes_nothing():
    db = DB()
    out = create(db, apply=False)
    assert out.applied is False and len(out.policy_ids) == 2
    assert db.policies == [] and db.epoch == 3 and db.commits == 0


def test_list_reports_state_without_values():
    db = DB()
    create(db)
    db.policies[0].update(end=NOW.replace(tzinfo=None), reason=ap.ENDED_REVOKED)

    class ListCur(Cur):
        def execute(self, sql, params=()):
            if sql == op.SQL_LIST:
                self.out = [
                    (
                        p["id"],
                        p["account"],
                        p["resource"],
                        p["mode"],
                        p["start"],
                        p["end"],
                        p["reason"],
                        p["epoch"],
                    )
                    for p in db.policies
                ]
                return
            super().execute(sql, params)

    conn = Conn(db)
    conn.cursor = lambda: ListCur(conn)  # type: ignore[method-assign]
    out = op.list_policies(conn, OWNER)
    assert out["policy_epoch"] == 4
    states = sorted(p["state"] for p in out["policies"])
    assert states == ["active", "ended"]
    assert set(out["policies"][0]) == {
        "policy_id",
        "account_id",
        "resource",
        "mode",
        "effective_from",
        "effective_to",
        "ended_reason",
        "version",
        "state",
    }


def test_schema_versions_are_the_code_constants():
    from portfolio_utils.snaptrade.sync import (  # pylint: disable=import-outside-toplevel
        ADAPTER_VERSION,
    )

    adapter, norm = op.schema_versions("activities")
    assert adapter == ADAPTER_VERSION and norm == "snaptrade-activities/1"
    assert op.schema_versions("positions")[1] == "snaptrade-normalize/1"

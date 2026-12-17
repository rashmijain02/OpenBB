"""Owner routes for auto-publish policy versions (FS-037, #1578).

Synthetic data only; the store is an in-memory fake of the MySQL store.
"""

# ruff: noqa: S101,D101,D102,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    auto_publish_routes as apr,
    owner_auth,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.portfolio_db import connector_control as cc
from portfolio_utils.portfolio_db.policy import (
    auto_publish as ap,
    owner_policies as op,
)

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-0123456789"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
ACCOUNT = str(uuid.UUID(int=0xA11CE))
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class Store:
    def __init__(self) -> None:
        self.created: list[op.CreateRequest] = []
        self.revoked: list[tuple] = []
        self.refuse: str | None = None
        self.fail = False

    def list(self, owner_id):
        return {"policy_epoch": 7, "policies": []}

    def create(self, req):
        if self.fail:
            raise RuntimeError("db down")
        if self.refuse:
            raise op.PolicyRefused(self.refuse)
        self.created.append(req)
        return op.PolicyChange(True, 8, ("p1", "p2"), 0)

    def revoke(self, owner_id, version):
        if self.refuse:
            raise op.PolicyRefused(self.refuse)
        self.revoked.append((owner_id, version))
        return op.PolicyChange(True, 9, (), 2)


class H:
    def __init__(self, client, store) -> None:
        self.client = client
        self.store = store

    def login(self):
        res = self.client.post(
            "/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH
        )
        assert res.status_code == 200, res.text
        cookie = res.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        self.client.cookies.clear()
        return {
            **AUTH,
            "Cookie": f"{owner_auth.COOKIE_NAME}={cookie}",
            owner_auth.CSRF_HEADER: res.json()["csrf_token"],
        }


def _app(tmp_path: Path, store):
    ev = EvidenceStore(tmp_path / "ev")
    ev.ensure()
    wizard = Wizard(ev, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    control = cc.ConnectorControl(cc.InMemoryControlRepository(), cc.InMemoryJobQueue())
    return create_app(wizard, control=control, policies=store, clock=lambda: NOW)


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> H:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    monkeypatch.delenv(ap.ENABLE_ENV, raising=False)
    store = Store()
    return H(TestClient(_app(tmp_path, store)), store)


BODY = {"accounts": [ACCOUNT], "resources": ["activities"], "expected_epoch": 7}


def test_list_reads_and_reports_off_by_default(h):
    res = h.client.get(apr.LIST_PATH, headers=AUTH)
    assert res.status_code == 200
    assert res.json() == {"enabled": False, "policy_epoch": 7, "policies": []}
    assert h.client.get(apr.LIST_PATH).status_code in (401, 403)


def test_create_and_revoke_need_owner_session_and_csrf(h, monkeypatch):
    monkeypatch.setenv(ap.ENABLE_ENV, "1")
    for path, body in ((apr.CREATE_PATH, BODY), (apr.REVOKE_PATH, {"all": True})):
        assert h.client.post(path, json=body, headers=AUTH).status_code == 403
        headers = h.login()
        headers.pop(owner_auth.CSRF_HEADER)
        assert h.client.post(path, json=body, headers=headers).status_code == 403
    assert h.store.created == [] and h.store.revoked == []


def test_create_is_refused_while_off(h):
    res = h.client.post(apr.CREATE_PATH, json=BODY, headers=h.login())
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "auto_publish_disabled"
    assert h.store.created == []


def test_create_binds_the_session_owner_and_explicit_scope(h, monkeypatch, caplog):
    monkeypatch.setenv(ap.ENABLE_ENV, "1")
    body = {**BODY, "owner_id": "someone-else", "pause_at_corrections": 2}
    with caplog.at_level(logging.INFO):
        res = h.client.post(apr.CREATE_PATH, json=body, headers=h.login())
    assert res.status_code == 200, res.text
    assert res.json()["version"] == 8 and res.json()["rows"] == 2
    (req,) = h.store.created
    assert req.owner_id == OWNER and req.accounts == (ACCOUNT,)
    assert req.resources == ("activities",) and req.pause_at_corrections == 2
    assert ACCOUNT not in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "accounts": "x"},
        {**BODY, "accounts": ["not-an-id"]},
        {**BODY, "resources": ["orders"]},
        {**BODY, "expected_epoch": "7"},
        {k: v for k, v in BODY.items() if k != "expected_epoch"},
        {**BODY, "include_source_cancellations": "yes"},
        {**BODY, "pause_at_rows": 0},
    ],
)
def test_create_validates_before_the_store(h, monkeypatch, body):
    monkeypatch.setenv(ap.ENABLE_ENV, "1")
    res = h.client.post(apr.CREATE_PATH, json=body, headers=h.login())
    assert res.status_code == 422, res.text
    assert h.store.created == []


def test_store_refusal_and_failure(h, monkeypatch):
    monkeypatch.setenv(ap.ENABLE_ENV, "1")
    h.store.refuse = "account_not_included"
    res = h.client.post(apr.CREATE_PATH, json=BODY, headers=h.login())
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "account_not_included"
    h.store.refuse, h.store.fail = None, True
    res = h.client.post(apr.CREATE_PATH, json=BODY, headers=h.login())
    assert res.status_code == 503


def test_revoke_works_while_off_by_version_or_all(h):
    headers = h.login()
    res = h.client.post(apr.REVOKE_PATH, json={"version": 8}, headers=headers)
    assert res.status_code == 200 and res.json()["policy_epoch"] == 9
    res = h.client.post(apr.REVOKE_PATH, json={"all": True}, headers=headers)
    assert res.status_code == 200
    assert h.store.revoked == [(OWNER, 8), (OWNER, None)]
    for body in ({}, {"version": 8, "all": True}, {"version": "8"}, {"all": "yes"}):
        res = h.client.post(apr.REVOKE_PATH, json=body, headers=headers)
        assert res.status_code == 422, body


def test_unknown_provider_and_unconfigured_store(h, tmp_path):
    res = h.client.get("/advisor/connectors/plaid/auto-publish-policies", headers=AUTH)
    assert res.status_code == 404
    bare = TestClient(_app(tmp_path / "b", None))
    assert bare.get(apr.LIST_PATH, headers=AUTH).status_code == 503

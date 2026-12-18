"""Owner route for the pointer rollback (#1640, PRD 21 step 3).

Synthetic data only; the store is an in-memory fake of the MySQL store.
"""

# ruff: noqa: S101,D101,D102,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    owner_auth,
    pointer_rollback_routes as prr,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.portfolio_db import connector_control as cc
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-0123456789"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
ACCOUNT = str(uuid.UUID(int=0xA11CE))
G1, G2 = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
REASON = "synthetic reason text canary-7731"
REASON_HASH = "sha256:" + hashlib.sha256(REASON.encode("utf-8")).hexdigest()


class Store:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.refuse: str | None = None
        self.fail = False

    def list(self, owner_id, account_id, resource):
        if resource not in pr.RESOURCES:
            raise pr.RollbackRefused("unsupported_resource")
        self.calls.append(("list", owner_id, account_id, resource))
        return {"account_id": account_id, "rolled_back": False, "generations": []}

    def rollback(self, req, *, apply):
        if self.fail:
            raise RuntimeError("db down")
        if self.refuse:
            raise pr.RollbackRefused(self.refuse)
        self.calls.append(("rollback", req, apply))
        return pr.RollbackResult(apply, "d" * 8, "a" * 64, G2, 2, G1, 1, "csv_import")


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
    return create_app(wizard, control=control, rollbacks=store, clock=lambda: NOW)


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> H:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    monkeypatch.delenv(f"{pr.ENV_PREFIX}USER", raising=False)
    store = Store()
    return H(TestClient(_app(tmp_path, store)), store)


BODY = {
    "account_id": ACCOUNT,
    "resource": "positions",
    "to_generation_id": G1,
    "expected_current_generation_id": G2,
    "reason": REASON,
}


def test_list_needs_the_token_and_the_owner_session(h):
    q = f"{prr.PATH}?account_id={ACCOUNT}&resource=positions"
    assert h.client.get(q).status_code in (401, 403)
    # the bearer token alone is not enough: the owner session is required too
    assert h.client.get(q, headers=AUTH).status_code == 403
    headers = h.login()
    bogus = {**AUTH, "Cookie": f"{owner_auth.COOKIE_NAME}=not-a-session"}
    assert h.client.get(q, headers=bogus).status_code == 403
    assert h.store.calls == []
    # a GET changes nothing, so the session cookie suffices (no CSRF token)
    headers.pop(owner_auth.CSRF_HEADER)
    res = h.client.get(q, headers=headers)
    assert res.status_code == 200
    assert h.store.calls == [("list", OWNER, ACCOUNT, "positions")]
    bad = h.client.get(f"{prr.PATH}?account_id={ACCOUNT}&resource=x", headers=headers)
    assert bad.status_code == 422


def test_list_session_must_belong_to_the_configured_owner(h, monkeypatch):
    headers = h.login()
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, str(uuid.UUID(int=0xBAD)))
    q = f"{prr.PATH}?account_id={ACCOUNT}&resource=positions"
    assert h.client.get(q, headers=headers).status_code == 403
    assert h.store.calls == []


def test_rollback_needs_owner_session_and_csrf(h):
    assert h.client.post(prr.PATH, json=BODY).status_code in (401, 403)
    assert h.client.post(prr.PATH, json=BODY, headers=AUTH).status_code == 403
    headers = h.login()
    headers.pop(owner_auth.CSRF_HEADER)
    assert h.client.post(prr.PATH, json=BODY, headers=headers).status_code == 403
    assert h.store.calls == []


def test_rollback_binds_the_session_owner_and_applies(h, caplog):
    body = {**BODY, "owner_id": "someone-else"}
    with caplog.at_level(logging.INFO):
        res = h.client.post(prr.PATH, json=body, headers=h.login())
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["applied"] is True and out["to_generation_no"] == 1
    ((_, req, apply),) = h.store.calls
    assert apply is True and req.owner_id == OWNER
    # #1714: the route stores only the hash, like the operator CLI
    assert req.channel == "owner_session" and req.reason == REASON_HASH
    assert REASON not in caplog.text


def test_dry_run_flag(h):
    res = h.client.post(prr.PATH, json={**BODY, "dry_run": True}, headers=h.login())
    assert res.status_code == 200 and res.json()["applied"] is False
    assert h.store.calls[0][2] is False
    res = h.client.post(prr.PATH, json={**BODY, "dry_run": "yes"}, headers=h.login())
    assert res.status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "resource": "activities"},
        {**BODY, "account_id": 7},
        {**BODY, "to_generation_id": "not-an-id"},
        {**BODY, "reason": ""},
        {k: v for k, v in BODY.items() if k != "expected_current_generation_id"},
        {**BODY, "to_generation_id": G2},
    ],
)
def test_rollback_validates_before_the_store(h, body):
    res = h.client.post(prr.PATH, json=body, headers=h.login())
    assert res.status_code == 422, res.text
    assert h.store.calls == []


def test_store_refusal_and_failure(h):
    h.store.refuse = "stale_pointer"
    res = h.client.post(prr.PATH, json=BODY, headers=h.login())
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "stale_pointer"
    h.store.refuse, h.store.fail = None, True
    res = h.client.post(prr.PATH, json=BODY, headers=h.login())
    assert res.status_code == 503


def test_unconfigured_store_answers_503(tmp_path, h):
    bare = H(TestClient(_app(tmp_path / "b", None)), None)
    q = f"{prr.PATH}?account_id={ACCOUNT}&resource=positions"
    assert bare.client.get(q, headers=AUTH).status_code == 403  # session first
    assert bare.client.get(q, headers=bare.login()).status_code == 503


# ---- #1714: the owner route keeps only the reason's hash ------------------------


def test_owner_route_never_passes_the_reason_text_on(h, caplog):
    with caplog.at_level(logging.DEBUG):
        res = h.client.post(
            prr.PATH, json={**BODY, "reason": f"  {REASON}  "}, headers=h.login()
        )
    assert res.status_code == 200, res.text
    ((_, req, _),) = h.store.calls
    # surrounding whitespace is stripped before hashing, as in reason_digest
    assert req.reason == REASON_HASH
    assert "canary-7731" not in repr(req)
    assert "canary-7731" not in res.text
    assert "canary-7731" not in caplog.text


def test_owner_route_hash_matches_the_cli_reason_file_hash(h, tmp_path):
    from portfolio_utils.portfolio_db.operator_auth import reason_digest

    path = tmp_path / "reason.txt"
    path.write_text(REASON + "\r\n", encoding="utf-8")
    res = h.client.post(prr.PATH, json=BODY, headers=h.login())
    assert res.status_code == 200, res.text
    ((_, req, _),) = h.store.calls
    assert req.reason == f"sha256:{reason_digest(str(path))}"


def test_owner_route_refusals_do_not_echo_the_reason(h, caplog):
    h.store.refuse = "stale_pointer"
    with caplog.at_level(logging.DEBUG):
        res = h.client.post(prr.PATH, json=BODY, headers=h.login())
        bad = h.client.post(
            prr.PATH, json={**BODY, "reason": REASON + "\x01"}, headers=h.login()
        )
    assert res.status_code == 409 and bad.status_code == 422
    for text in (res.text, bad.text, caplog.text):
        assert "canary-7731" not in text

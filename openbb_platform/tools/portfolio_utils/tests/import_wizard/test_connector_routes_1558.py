"""Connector control routes (FS-017 #1558): owner session + CSRF, enqueue only."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import owner_auth
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.portfolio_db import connector_control as cc

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = "/connectors/snaptrade"

MUTATING = [
    (f"{BASE}/consent", {"policy_version": "v1", "resources": ["positions"]}),
    (f"{BASE}/consent/revoke", {}),
    (f"{BASE}/pause", {}),
    (f"{BASE}/resume", {}),
    (f"{BASE}/sync-jobs", {"resources": ["positions"]}),
    ("/owner/session/end", {}),
]


class Harness:
    def __init__(self, client: TestClient, repo, queue) -> None:
        self.client = client
        self.repo = repo
        self.queue = queue

    def login(self) -> dict[str, str]:
        res = self.client.post(
            "/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH
        )
        assert res.status_code == 200, res.text
        cookie = _cookie(res)
        self.client.cookies.clear()  # send the cookie explicitly, never from the jar
        return {
            **AUTH,
            "Cookie": f"{owner_auth.COOKIE_NAME}={cookie}",
            owner_auth.CSRF_HEADER: res.json()["csrf_token"],
        }


def _cookie(res) -> str:
    raw = res.headers.get("set-cookie", "")
    return raw.split(";", 1)[0].split("=", 1)[1]


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> Harness:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wizard = Wizard(store, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "consent_required"))
    queue = cc.InMemoryJobQueue()
    control = cc.ConnectorControl(repo, queue)
    app = create_app(wizard, control=control)
    return Harness(TestClient(app), repo, queue)


# -- owner session -------------------------------------------------------------


def test_session_cookie_is_httponly_strict_secure(h: Harness) -> None:
    res = h.client.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    assert OWNER_SECRET not in res.text


def test_wrong_owner_secret_is_rejected(h: Harness) -> None:
    res = h.client.post("/owner/session", json={"secret": "nope"}, headers=AUTH)
    assert res.status_code == 403
    assert "set-cookie" not in res.headers


def test_login_needs_the_widget_token_too(h: Harness) -> None:
    res = h.client.post("/owner/session", json={"secret": OWNER_SECRET})
    assert res.status_code == 403


def test_owner_secret_equal_to_widget_token_fails_closed(h, monkeypatch) -> None:
    monkeypatch.setenv(owner_auth.SECRET_ENV, TOKEN)
    res = h.client.post("/owner/session", json={"secret": TOKEN}, headers=AUTH)
    assert res.status_code == 503


def test_unconfigured_owner_secret_fails_closed(h, monkeypatch) -> None:
    monkeypatch.delenv(owner_auth.SECRET_ENV)
    res = h.client.post("/owner/session", json={"secret": ""}, headers=AUTH)
    assert res.status_code == 503


def test_owner_secret_file_wins(h, tmp_path, monkeypatch) -> None:
    secret = tmp_path / "owner"
    secret.write_text("file-owner-secret", encoding="utf-8")
    monkeypatch.setenv(owner_auth.SECRET_FILE_ENV, str(secret))
    bad = h.client.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    assert bad.status_code == 403
    ok = h.client.post(
        "/owner/session", json={"secret": "file-owner-secret"}, headers=AUTH
    )
    assert ok.status_code == 200


def test_repeated_failures_lock_out_login(h: Harness) -> None:
    for _ in range(owner_auth.MAX_FAILURES):
        h.client.post("/owner/session", json={"secret": "x"}, headers=AUTH)
    res = h.client.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    assert res.status_code == 429


def test_session_end_invalidates_session(h: Harness) -> None:
    owner = h.login()
    assert h.client.post("/owner/session/end", headers=owner).status_code == 200
    res = h.client.post(f"{BASE}/pause", headers=owner)
    assert res.status_code == 403


def test_expired_session_is_rejected() -> None:
    now = [1000.0]
    sessions = owner_auth.OwnerSessions(ttl_seconds=60, clock=lambda: now[0])
    sid, csrf = sessions.create(OWNER)
    assert sessions.validate(sid, csrf) == OWNER
    now[0] += 61
    with pytest.raises(owner_auth.OwnerAuthError):
        sessions.validate(sid, csrf)


# -- negative tests: every mutating route --------------------------------------


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_widget_token_alone_is_rejected(h: Harness, path, body) -> None:
    res = h.client.post(path, json=body, headers=AUTH)
    assert res.status_code == 403
    assert h.queue.requests == []
    assert cc.read_policy_epoch(h.repo, OWNER) == 0


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_session_without_csrf_is_rejected(h: Harness, path, body) -> None:
    owner = h.login()
    del owner[owner_auth.CSRF_HEADER]
    assert h.client.post(path, json=body, headers=owner).status_code == 403
    assert cc.read_policy_epoch(h.repo, OWNER) == 0


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_session_with_wrong_csrf_is_rejected(h: Harness, path, body) -> None:
    owner = h.login()
    owner[owner_auth.CSRF_HEADER] = "forged"
    assert h.client.post(path, json=body, headers=owner).status_code == 403


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_csrf_without_session_cookie_is_rejected(h: Harness, path, body) -> None:
    owner = h.login()
    del owner["Cookie"]
    assert h.client.post(path, json=body, headers=owner).status_code == 403


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_csrf_of_another_session_is_rejected(h: Harness, path, body) -> None:
    first = h.login()
    second = h.login()
    first[owner_auth.CSRF_HEADER] = second[owner_auth.CSRF_HEADER]
    assert h.client.post(path, json=body, headers=first).status_code == 403


@pytest.mark.parametrize(("path", "body"), MUTATING)
def test_owner_session_needs_widget_token_too(h: Harness, path, body) -> None:
    owner = h.login()
    del owner["Authorization"]
    assert h.client.post(path, json=body, headers=owner).status_code == 403


# -- AT-01 and enqueue-only ----------------------------------------------------


def test_sync_without_consent_is_blocked_and_status_readable(h: Harness) -> None:
    owner = h.login()
    res = h.client.post(
        f"{BASE}/sync-jobs", json={"resources": ["positions"]}, headers=owner
    )
    assert res.status_code == 409
    assert res.json()["detail"]["blocked_reason"] == "consent_required"
    assert h.queue.requests == []
    status = h.client.get(f"{BASE}/status", headers=AUTH).json()
    assert status["blocked"] is True
    assert status["blocked_reason"] == "consent_required"


def test_consent_then_enqueue_only(h: Harness) -> None:
    owner = h.login()
    res = h.client.post(
        f"{BASE}/consent",
        json={"policy_version": "v1", "resources": ["positions", "accounts"]},
        headers=owner,
    )
    assert res.status_code == 200
    assert res.json()["policy_epoch"] == 1
    res = h.client.post(
        f"{BASE}/sync-jobs", json={"resources": ["positions"]}, headers=owner
    )
    assert res.status_code == 202
    body = res.json()
    assert set(body) == {"message", "job_id", "state"}
    assert body["state"] == "queued"
    [req] = h.queue.requests
    assert req.owner_id == OWNER and req.policy_epoch == 1
    job = h.client.get(f"{BASE}/sync-jobs/{body['job_id']}", headers=AUTH)
    assert job.status_code == 200
    assert set(job.json()) == {"job_id", "state", "queued_at", "error_class"}
    assert h.client.get(f"{BASE}/sync-jobs/nope", headers=AUTH).status_code == 404


def test_session_owner_drives_the_gate_not_the_request(h: Harness) -> None:
    h.repo.add_binding(cc.Binding("bind-2", OTHER, "snaptrade", "ready"))
    h.repo.record_consent(
        cc.ConsentRecord(
            "c-other",
            OTHER,
            "snaptrade",
            "v1",
            ("positions",),
            cc.datetime.now(cc.timezone.utc),
        )
    )
    owner = h.login()
    res = h.client.post(
        f"{BASE}/sync-jobs",
        json={"resources": ["positions"], "owner_id": OTHER},
        headers=owner,
    )
    assert res.status_code == 409
    assert h.queue.requests == []


def test_pause_and_resume_bump_epoch_and_block(h: Harness) -> None:
    owner = h.login()
    h.client.post(
        f"{BASE}/consent",
        json={"policy_version": "v1", "resources": ["positions"]},
        headers=owner,
    )
    assert h.client.post(f"{BASE}/pause", headers=owner).json()["policy_epoch"] == 2
    res = h.client.post(
        f"{BASE}/sync-jobs", json={"resources": ["positions"]}, headers=owner
    )
    assert res.json()["detail"]["blocked_reason"] == "paused"
    assert h.client.post(f"{BASE}/pause", headers=owner).status_code == 409
    assert h.client.post(f"{BASE}/resume", headers=owner).json()["policy_epoch"] == 3
    rev = h.client.post(f"{BASE}/consent/revoke", headers=owner)
    assert rev.json()["policy_epoch"] == 4
    assert h.client.get(f"{BASE}/status", headers=AUTH).json()["policy_epoch"] == 4


def test_unsupported_resource_and_bad_body(h: Harness) -> None:
    owner = h.login()
    res = h.client.post(
        f"{BASE}/consent",
        json={"policy_version": "v1", "resources": ["orders"]},
        headers=owner,
    )
    assert res.status_code == 422
    res = h.client.post(
        f"{BASE}/consent", content=b"[1]", headers={**owner, "Content-Type": "x"}
    )
    assert res.status_code == 400


def test_unknown_provider_is_404(h: Harness) -> None:
    owner = h.login()
    assert h.client.get("/connectors/plaid/status", headers=AUTH).status_code == 404
    assert h.client.post("/connectors/plaid/pause", headers=owner).status_code == 404


# -- reads: token gated, allowlist only ------------------------------------------


def test_status_is_token_gated_and_allowlisted(h: Harness) -> None:
    assert h.client.get(f"{BASE}/status").status_code == 403
    res = h.client.get(f"{BASE}/status", headers=AUTH)
    assert res.status_code == 200
    assert set(res.json()) == cc.STATUS_FIELDS
    assert OWNER not in res.text and "bind-1" not in res.text
    assert h.client.get(f"{BASE}/sync-jobs/x").status_code == 403


def test_no_secret_in_logs_or_responses(h: Harness, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        owner = h.login()
        h.client.post("/owner/session", json={"secret": "bad-guess"}, headers=AUTH)
        h.client.post(
            f"{BASE}/consent",
            json={"policy_version": "v1", "resources": ["positions"]},
            headers=owner,
        )
    text = caplog.text
    assert OWNER_SECRET not in text and "bad-guess" not in text
    assert owner[owner_auth.CSRF_HEADER] not in text
    assert OWNER not in text

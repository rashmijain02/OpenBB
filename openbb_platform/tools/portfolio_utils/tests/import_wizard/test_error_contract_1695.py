"""Import-wizard wire contract (#1695): error object, codes, instants, names.

The wizard routes use the same error object as the canonical read API
(``{code, message, retryable}``, see ``portfolio_db.wire_contract``): a bad
bearer token is 401 ``unauthorized`` (was 403 ``{detail}``), every 503 carries
``Retry-After``, instants end in ``Z`` and the panel uses the control plane's
field names. Synthetic values only; no database, broker or SnapTrade access.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    app as wizard_app,
    connector_panel as cp,
    owner_auth,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    wire_contract as wc,
)
from portfolio_utils.portfolio_db.read_api.router import (
    OWNER_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    create_app as create_read_app,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.snaptrade_cache.read_api import router as mirror_router
from portfolio_utils.snaptrade_cache.read_api.service import MirrorScope

from ..portfolio_db.read_api_fakes import (
    OWNER as READ_OWNER,
    FakeRepository,
    seeded_store,
)

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BAD = {"Authorization": "Bearer wrong"}
OWNER = "00000000-0000-4000-8000-00000000000a"
BINDING = "30000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
RETRIEVED = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
PUBLISHED = datetime(2026, 12, 16, 11, 30, tzinfo=timezone.utc)


class Queue(cc.InMemoryJobQueue):
    """A queue whose last retrieval and publication are known."""

    def last_success(self, owner_id, provider):
        del owner_id, provider
        return RETRIEVED, PUBLISHED


def _control() -> cc.ConnectorControl:
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BINDING, OWNER, "snaptrade", "consent_required"))
    return cc.ConnectorControl(repo, Queue())


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wizard = Wizard(store, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    return TestClient(create_app(wizard, control=_control(), clock=lambda: NOW))


def _read_api_unauthorized(monkeypatch) -> dict:
    monkeypatch.setenv(TOKEN_ENV, "synthetic-read-token-0001")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, READ_OWNER)
    svc = ReadService(FakeRepository(seeded_store()))
    with TestClient(create_read_app(service=svc)) as c:
        res = c.get("/api/v1/portfolio/accounts", headers=BAD)
    assert res.status_code == 401
    return res.json()["errors"][0]


# -- error object and status codes -------------------------------------------


@pytest.mark.parametrize("headers", [{}, BAD])
def test_bad_token_is_401_with_the_read_api_error_object(client, headers):
    res = client.get("/w/history", headers=headers)
    assert res.status_code == 401
    body = res.json()
    assert body["code"] == "unauthorized"
    assert body["message"] == "authorized connection required"
    assert body["retryable"] is False


def test_wizard_and_read_api_share_one_error_object(client, monkeypatch):
    wizard = client.get("/w/history", headers=BAD).json()
    read = _read_api_unauthorized(monkeypatch)
    assert set(read) == wc.ERROR_KEYS
    assert {k: wizard[k] for k in wc.ERROR_KEYS} == read


def test_unconfigured_token_is_503_not_configured_with_retry_after(client, monkeypatch):
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    res = client.get("/w/history", headers=AUTH)
    assert res.status_code == 503
    assert res.headers["Retry-After"] == wc.RETRY_AFTER_S
    assert res.json()["code"] == "not_configured"
    assert res.json()["retryable"] is False


def test_route_errors_carry_code_message_and_deprecated_detail(client):
    res = client.get("/pm/no-such-view", headers=AUTH)
    assert res.status_code == 404
    body = res.json()
    assert body["code"] == "not_found" and body["message"] == "unknown view"
    assert body["detail"] == {"message": "unknown view"}  # deprecated alias


def test_route_503_carries_retry_after(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.delenv("IMPORT_WIZARD_EVIDENCE_DIR", raising=False)
    res = TestClient(create_app(None)).get("/w/history", headers=AUTH)
    assert res.status_code == 503
    assert res.headers["Retry-After"] == wc.RETRY_AFTER_S
    assert res.json()["code"] == "not_configured"


def test_a_refusal_reason_becomes_the_code(client):
    # unknown job: plain 404; a dict ``reason`` (auto-publish, batches) wins
    res = client.get("/connectors/snaptrade/sync-jobs/nope", headers=AUTH)
    assert res.status_code == 404 and res.json()["code"] == "not_found"
    refusal = {"message": "policy change refused", "reason": "policy_epoch_changed"}

    @client.app.get("/contract-test/refusal")
    def refused() -> None:
        raise HTTPException(409, refusal)

    res = client.get("/contract-test/refusal", headers=AUTH)
    assert res.status_code == 409
    assert res.json()["code"] == "policy_epoch_changed"
    assert res.json()["message"] == "policy change refused"


# -- 503 codes are explicit (#1695 review) ---------------------------------


def test_an_unclassified_503_is_never_inferred_or_retryable():
    # the message no longer picks the code: no "not configured" sniffing
    body = wc.error_object(503, "token not configured")
    assert body == {
        "code": "unavailable",
        "message": "token not configured",
        "retryable": False,
    }


@pytest.mark.parametrize(
    ("code", "retryable"),
    [("not_configured", False), ("unavailable", True), ("partially_applied", False)],
)
def test_an_explicit_503_code_sets_retryable(code, retryable):
    assert wc.error_object(503, "m", code)["retryable"] is retryable


def test_an_explicit_retryable_wins_over_the_code():
    assert wc.error_object(503, "m", "unavailable", False)["retryable"] is False


def _raise_canonical_config_error(env=None):
    del env
    raise pm_canonical.CanonicalConfigError("PDP_READ_API_OWNER_ID is missing")


@pytest.mark.parametrize("path", ["/contract-test/pm", "/contract-test/advisor"])
def test_canonical_settings_missing_is_not_configured(client, monkeypatch, path):
    """``app.py`` pm/advisor sources: a message without "not configured"."""
    monkeypatch.setattr(pm_canonical, "from_env", _raise_canonical_config_error)
    monkeypatch.setattr(
        wizard_app.advisor_canonical, "from_env", _raise_canonical_config_error
    )

    @client.app.get("/contract-test/pm")
    def pm_route() -> None:
        wizard_app.pm_render_source(None, "view", {})

    @client.app.get("/contract-test/advisor")
    def advisor_route() -> None:
        wizard_app.advisor_source(None)

    res = client.get(path, headers=AUTH)
    assert res.status_code == 503
    assert res.headers["Retry-After"] == wc.RETRY_AFTER_S
    body = res.json()
    assert body["code"] == "not_configured"
    assert body["retryable"] is False
    assert body["message"] == "PDP_READ_API_OWNER_ID is missing"


def _is_explicit_503_detail(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):  # app.py _not_configured / _unavailable
        return getattr(node.func, "id", "") in {"_not_configured", "_unavailable"}
    if not isinstance(node, ast.Dict):
        return False
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant) and key.value == "code":
            return True
        name = getattr(value, "id", None) or getattr(value, "attr", "")
        if key is None and name.endswith("_503"):
            return True
    return False


def test_every_wizard_503_names_its_code():
    """No 503 in the import wizard falls back to the default code."""
    root = Path(wizard_app.__file__).parent
    missing = []
    for path in sorted(root.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", "") in {"HTTPException", "gate_error"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 503
            ):
                continue
            if getattr(node.func, "id", "") == "gate_error":
                ok = len(node.args) == 3
            else:
                ok = len(node.args) > 1 and _is_explicit_503_detail(node.args[1])
            if not ok:
                missing.append(f"{path.name}:{node.lineno}")
    assert not missing, missing


# -- 401 names the scheme (#1695 review) ------------------------------------


@pytest.mark.parametrize("headers", [{}, BAD])
def test_wizard_401_carries_www_authenticate_bearer(client, headers):
    res = client.get("/w/history", headers=headers)
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"] == "Bearer"


def test_read_api_401_carries_www_authenticate_bearer(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "synthetic-read-token-0001")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, READ_OWNER)
    svc = ReadService(FakeRepository(seeded_store()))
    with TestClient(create_read_app(service=svc)) as c:
        res = c.get("/api/v1/portfolio/accounts", headers=BAD)
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"] == "Bearer"


def test_mirror_read_api_401_carries_www_authenticate_bearer():
    assert mirror_router._response({}, 401).headers["WWW-Authenticate"] == "Bearer"
    assert "WWW-Authenticate" not in mirror_router._response({}, 503).headers


# -- instants and names ------------------------------------------------------


def test_connector_status_instants_are_rfc3339_z(client):
    body = client.get("/connectors/snaptrade/status", headers=AUTH).json()
    assert body[wc.LAST_RETRIEVAL] == "2026-12-16T10:00:00Z"
    assert body[wc.LAST_PUBLICATION] == "2026-12-16T11:30:00Z"


class Mirror:
    def __init__(self, summary: dict) -> None:
        self.summary = summary

    def coverage(self, scope, cursor=None, limit=100):
        del scope, cursor, limit
        return {
            "data": [
                {
                    "account_ref": "acct_" + "0" * 24,
                    "resource": "positions",
                    "state": "verified_empty",
                    "complete_through": "2026-12-16",
                }
            ],
            "pagination": {"next_cursor": None},
        }

    def sync_status(self, scope, limit=100):
        del scope, limit
        return {"data": [], "meta": {"summary": self.summary}}


def _panel_row(summary: dict, published: str | None) -> dict:
    control = _control()
    raw = control.status

    def status(owner_id, provider):
        body = raw(owner_id, provider)
        body[wc.LAST_PUBLICATION] = published
        return body

    control.status = status  # type: ignore[method-assign]
    sources = cp.PanelSources(
        control=lambda: control,
        mirror=Mirror(summary),
        scope=MirrorScope(OWNER, BINDING, b"k" * 32),
    )
    return cp.status_row(sources, OWNER, now=NOW, owner_controls_ready=True)


def test_panel_uses_canonical_names_and_keeps_the_deprecated_alias():
    row = _panel_row({}, "2026-12-16T11:30:00+00:00")
    assert row[wc.LAST_PUBLICATION] == "2026-12-16T11:30:00Z"  # normalised
    assert row["last_successful_publication_at"] == row[wc.LAST_PUBLICATION]
    cols = widgets_manifest()["snaptrade_status"]["data"]["table"]["columnsDefs"]
    assert wc.LAST_PUBLICATION in {c["field"] for c in cols}


def test_panel_reads_the_mirror_retrieval_under_its_canonical_name():
    later = "2026-12-17T09:00:00Z"  # newer than the control plane's
    row = _panel_row({wc.LAST_RETRIEVAL: later}, None)
    assert row[wc.LAST_RETRIEVAL] == later
    assert row[wc.LAST_PUBLICATION] is None


def test_panel_coverage_text_spells_verified_empty_like_the_read_api():
    assert cp._coverage_text(
        [{"resource": "positions", "state": "verified_empty"}]
    ) == ("positions: verified-empty")

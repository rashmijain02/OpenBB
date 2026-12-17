"""Local erasure routes (FS-039 #1580): owner session + CSRF, preview then confirm.

Synthetic, in memory; the service and store are the in-memory ones.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import owner_auth
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    erasure as er,
    erasure_ledger as el,
)

from .test_connector_routes_1558 import AUTH, BASE, OWNER, OWNER_SECRET, TOKEN

PREVIEW = f"{BASE}/erasure/preview"
CONFIRM = f"{BASE}/erasure/confirm"


class Harness:
    def __init__(self, client, repo, store) -> None:
        self.client, self.repo, self.store = client, repo, store

    def login(self) -> dict[str, str]:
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


def _app(tmp_path: Path, monkeypatch, with_erasure: bool = True):
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    monkeypatch.delenv("PDP_ERASER_DB_USER", raising=False)
    store_dir = EvidenceStore(tmp_path / "ev")
    store_dir.ensure()
    wizard = Wizard(store_dir, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    repo = cc.InMemoryControlRepository()
    repo.add_binding(
        cc.Binding("bind-1", OWNER, "snaptrade", "disconnected"), "locked:key-1"
    )
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue())
    store = er.InMemoryErasureStore(
        repo,
        [er.MemRow("source_transactions", OWNER, "snaptrade", "bind-1")],
        [
            er.MemRow("account_snapshots", OWNER, "snaptrade", account_id="a1"),
            er.MemRow("account_snapshots", OWNER, "csv_import", account_id="a1"),
        ],
        {"a1": "Brokerage ...0001"},
    )
    service = None
    if with_erasure:
        service = er.ErasureService(control, store, el.ledger_from_env())
    app = create_app(wizard, control=control, erasure=service)
    return Harness(TestClient(app), repo, store)


@pytest.fixture
def h(tmp_path, monkeypatch) -> Harness:
    return _app(tmp_path, monkeypatch)


@pytest.mark.parametrize("path", [PREVIEW, CONFIRM])
def test_erasure_routes_need_token_owner_session_and_csrf(h, path):
    body = {"preview_sha256": "a" * 64, "confirm_token": "x", "confirm": "erase"}
    assert h.client.post(path, json=body).status_code in (401, 403)
    assert h.client.post(path, json=body, headers=AUTH).status_code in (401, 403)
    headers = h.login()
    no_csrf = {k: v for k, v in headers.items() if k != owner_auth.CSRF_HEADER}
    assert h.client.post(path, json=body, headers=no_csrf).status_code == 403
    assert len(h.store.canonical) == 2 and h.repo.erasures == []


def test_preview_then_separate_confirmation_erases_snaptrade_only(h):
    headers = h.login()
    res = h.client.post(PREVIEW, headers=headers)
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["preview"]["derived"] == {"account_snapshots": 1}
    assert out["preview"]["evidence"] == {"source_transactions": 1}
    assert out["confirmation_word"] == "erase"
    assert len(h.store.canonical) == 2  # the preview changed nothing
    body = {
        "preview_sha256": out["preview_sha256"],
        "confirm_token": out["confirm_token"],
        "confirm": "erase",
    }
    bad = h.client.post(CONFIRM, json={**body, "confirm": "yes"}, headers=headers)
    assert bad.status_code == 422
    done = h.client.post(CONFIRM, json=body, headers=headers)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "erased"
    assert done.json()["vendor_data_erased"] is False
    assert [r.source_kind for r in h.store.canonical] == ["csv_import"]
    again = h.client.post(CONFIRM, json=body, headers=headers)
    assert again.status_code == 409


def test_confirm_with_another_hash_is_refused(h):
    headers = h.login()
    out = h.client.post(PREVIEW, headers=headers).json()
    body = {
        "preview_sha256": "f" * 64,
        "confirm_token": out["confirm_token"],
        "confirm": "erase",
    }
    res = h.client.post(CONFIRM, json=body, headers=headers)
    assert res.status_code == 422 and res.json()["detail"]["reason"] == "token_invalid"
    assert len(h.store.canonical) == 2


def test_body_cannot_choose_the_actor_or_owner(h):
    """The owner and actor come from the session, never from the body."""
    headers = h.login()
    out = h.client.post(PREVIEW, headers=headers).json()
    body = {
        "preview_sha256": out["preview_sha256"],
        "confirm_token": out["confirm_token"],
        "confirm": "erase",
        "actor": "agent",
        "owner_id": "00000000-0000-4000-8000-00000000000b",
    }
    res = h.client.post(CONFIRM, json=body, headers=headers)
    assert res.status_code == 200
    assert h.repo.erasures[0].owner_id == OWNER


def test_unconfigured_erasure_answers_503(tmp_path, monkeypatch):
    h = _app(tmp_path, monkeypatch, with_erasure=False)
    headers = h.login()
    assert h.client.post(PREVIEW, headers=headers).status_code == 503


def test_build_erasure_refuses_the_in_memory_control_store(tmp_path, monkeypatch):
    """#1580 review: erasure is only built over the MySQL control repository."""
    from portfolio_utils.import_wizard import connector_routes as cr
    from portfolio_utils.portfolio_db.connector_control_mysql import (
        MySqlControlRepository,
    )

    monkeypatch.setenv("PDP_ERASER_DB_USER", "synthetic-eraser")
    monkeypatch.setenv("PDP_ERASER_DB_PASSWORD", "x")
    memory = cc.ConnectorControl(cc.InMemoryControlRepository(), cc.InMemoryJobQueue())
    assert cr.build_erasure(memory) is None
    mysql = cc.ConnectorControl(
        MySqlControlRepository(connect=lambda _db: None), cc.InMemoryJobQueue()
    )
    assert isinstance(cr.build_erasure(mysql), er.ErasureService)

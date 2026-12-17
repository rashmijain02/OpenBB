"""Lifecycle routes (FS-038 #1579): disconnect, reconnect and lifecycle text."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import pytest
from portfolio_utils.import_wizard import owner_auth
from portfolio_utils.portfolio_db import connector_control as cc

from .test_connector_routes_1558 import AUTH, BASE, OWNER, h  # noqa: F401

NEW = [
    (f"{BASE}/disconnect", {"confirm": "disconnect"}),
    (f"{BASE}/reconnect", {"secret_ref": "snaptrade-key-2"}),
]


def _ready(h) -> None:  # noqa: F811
    h.repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "ready"), "key-1")
    h.repo.record_consent(
        cc.ConsentRecord(
            "c-1", OWNER, "snaptrade", "v1", ("positions",), cc._now()  # noqa: SLF001
        )
    )


@pytest.mark.parametrize(("path", "body"), NEW)
def test_lifecycle_routes_need_token_owner_and_csrf(h, path, body):  # noqa: F811
    _ready(h)
    assert h.client.post(path, json=body).status_code in (401, 403)
    assert h.client.post(path, json=body, headers=AUTH).status_code in (401, 403)
    headers = h.login()
    no_csrf = {k: v for k, v in headers.items() if k != owner_auth.CSRF_HEADER}
    assert h.client.post(path, json=body, headers=no_csrf).status_code == 403
    assert h.repo.binding(OWNER, "snaptrade").state == "ready"
    assert h.repo.epochs == []


def test_disconnect_route_needs_confirmation_and_is_local(h):  # noqa: F811
    _ready(h)
    headers = h.login()
    res = h.client.post(f"{BASE}/disconnect", json={}, headers=headers)
    assert res.status_code == 422
    assert h.repo.binding(OWNER, "snaptrade").state == "ready"
    res = h.client.post(
        f"{BASE}/disconnect", json={"confirm": "disconnect"}, headers=headers
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["connection_state"] == "disconnected"
    assert body["policy_epoch"] == 1
    assert body["upstream_revoked"] is False
    assert body["vendor_data_erased"] is False
    assert "does not revoke" in body["notice"].lower()
    assert h.repo.secret_ref("bind-1").startswith(cc.LOCKED_SECRET_PREFIX)
    again = h.client.post(
        f"{BASE}/disconnect", json={"confirm": "disconnect"}, headers=headers
    )
    assert again.status_code == 409


def test_reconnect_route_enqueues_nothing_and_goes_verifying(h):  # noqa: F811
    _ready(h)
    headers = h.login()
    h.client.post(f"{BASE}/disconnect", json={"confirm": "disconnect"}, headers=headers)
    res = h.client.post(
        f"{BASE}/reconnect", json={"secret_ref": "snaptrade-key-2"}, headers=headers
    )
    assert res.status_code == 409  # consent was revoked by the disconnect
    h.client.post(
        f"{BASE}/consent",
        json={"policy_version": "v2", "resources": ["accounts", "positions"]},
        headers=headers,
    )
    bad = h.client.post(
        f"{BASE}/reconnect", json={"secret_ref": ["x"]}, headers=headers
    )
    assert bad.status_code == 422
    res = h.client.post(
        f"{BASE}/reconnect", json={"secret_ref": "snaptrade-key-2"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["connection_state"] == "verifying"
    assert "snaptrade-key-2" not in res.text  # the name is not echoed
    assert h.queue.requests == []


def test_lifecycle_text_route_is_token_gated_and_distinct(h):  # noqa: F811
    assert h.client.get(f"{BASE}/lifecycle").status_code in (401, 403)
    res = h.client.get(f"{BASE}/lifecycle", headers=AUTH)
    assert res.status_code == 200
    data = res.json()
    assert set(data) == {"pause", "local_disconnect", "upstream_revoke", "vendor_erase"}
    assert data["upstream_revoke"]["performed_here"] is False
    assert h.client.get("/connectors/other/lifecycle", headers=AUTH).status_code == 404

"""MCP ``pdp_status`` wire contract (#1695, coarsened by #1736).

Under the owner's 2026-12-18 decision the status-only tool reports freshness
only as the shared class: it carries no retrieval/publication timestamps and no
``verified-empty`` spelling (verified-empty reports as ``hit``). Surfaces that
still carry timestamps (read API, wizard, panel) keep their RFC 3339 ``Z``
checks in their own test files. Synthetic values only; no database.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_mcp_server.adapters import pdp_status as adapter
from portfolio_utils.portfolio_db import wire_contract as wc
from portfolio_utils.portfolio_db.read_api import status as pdp_status

_TIMESTAMP_FIELDS = {
    wc.LAST_RETRIEVAL,
    wc.LAST_PUBLICATION,
    *wc.DEPRECATED_ALIASES,
}


def _all_keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _all_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _all_keys(v)}
    return set()


def test_pdp_status_model_has_no_timestamp_fields():
    fields = set(adapter.PdpStatus.model_fields)
    assert not _TIMESTAMP_FIELDS & fields
    assert "policy_epoch" not in fields
    assert not {f for f in fields if f.endswith("_at")}


def test_pdp_status_model_has_no_verified_empty_spelling():
    assert "verified_empty" not in adapter.PdpCacheStates.model_fields
    props = adapter.PdpCacheStates.model_json_schema()["properties"]
    assert wc.VERIFIED_EMPTY not in props
    assert set(props) == {"hit", "stale", "miss"}


def test_summary_with_timestamps_does_not_leak_them():
    stamp = "2026-12-16T10:00:00Z"
    summary = pdp_status.empty_status(pdp_status.NOT_CONFIGURED)
    summary.update({wc.LAST_RETRIEVAL: stamp, wc.LAST_PUBLICATION: stamp})
    body = adapter.build_pdp_status(lambda: summary).model_dump(by_alias=True)
    assert stamp not in json.dumps(body, default=str)
    assert not _TIMESTAMP_FIELDS & _all_keys(body)


def test_route_body_carries_no_timestamps_or_verified_empty():
    app = FastAPI()
    app.include_router(adapter.router)
    body = TestClient(app).get("/api/v1/pdp/status").json()
    keys = _all_keys(body)
    assert not _TIMESTAMP_FIELDS & keys
    assert "policy_epoch" not in keys
    assert wc.VERIFIED_EMPTY not in keys
    assert wc.VERIFIED_EMPTY not in json.dumps(body)

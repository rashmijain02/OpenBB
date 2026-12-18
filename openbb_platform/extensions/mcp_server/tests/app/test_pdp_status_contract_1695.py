"""MCP ``pdp_status`` wire contract (#1695).

The status-only tool uses the shared PDP names and instant format
(``portfolio_db.wire_contract``): the control plane's
``last_successful_retrieval_at`` / ``last_publication_at``, RFC 3339 UTC with
``Z`` (an offset form fails closed to ``unavailable``) and the read API's
``verified-empty`` spelling. Synthetic values only; no database.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

import re
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_mcp_server.adapters import pdp_status as adapter
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    wire_contract as wc,
)
from portfolio_utils.portfolio_db.read_api import status as pdp_status

STAMP = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def _summary(**extra) -> dict:
    body = pdp_status.empty_status(pdp_status.NOT_CONFIGURED)
    body.update(extra)
    return body


def test_timestamp_fields_use_the_shared_names():
    fields = set(adapter.PdpStatus.model_fields)
    assert {wc.LAST_RETRIEVAL, wc.LAST_PUBLICATION} <= fields
    # the same names the control plane and the wizard panel emit
    assert {wc.LAST_RETRIEVAL, wc.LAST_PUBLICATION} <= set(cc.STATUS_FIELDS)
    assert not set(wc.DEPRECATED_ALIASES) & fields  # no deprecated spelling


def test_contract_instants_pass_and_offset_instants_fail_closed():
    stamp = wc.instant(STAMP)
    ok = adapter.build_pdp_status(
        lambda: _summary(**{wc.LAST_RETRIEVAL: stamp, wc.LAST_PUBLICATION: stamp})
    )
    assert ok.availability == pdp_status.NOT_CONFIGURED
    assert getattr(ok, wc.LAST_RETRIEVAL) == "2026-12-16T10:00:00Z"
    offset = adapter.build_pdp_status(
        lambda: _summary(**{wc.LAST_RETRIEVAL: STAMP.isoformat()})
    )
    assert offset.availability == pdp_status.UNAVAILABLE


@pytest.mark.parametrize("stamp", [STAMP, datetime(2026, 12, 16, 10, 0, 0, 5)])
def test_every_contract_instant_matches_the_tool_pattern(stamp):
    pattern = adapter.PdpStatus.model_fields[wc.LAST_RETRIEVAL].metadata
    regex = next(m.pattern for m in pattern if getattr(m, "pattern", None))
    assert re.fullmatch(regex, wc.instant(stamp))


def test_route_body_uses_the_verified_empty_spelling():
    app = FastAPI()
    app.include_router(adapter.router)
    body = TestClient(app).get("/api/v1/pdp/status").json()
    assert set(body) >= {wc.LAST_RETRIEVAL, wc.LAST_PUBLICATION}
    alias = adapter.PdpCacheStates.model_fields["verified_empty"].alias
    assert alias == wc.VERIFIED_EMPTY

"""Production demo-off posture for the 23 advisor PI widgets (#1536).

Production runs ``PI_DEMO_MODE=off`` with ``PI_ALLOW_DEMO_ACCOUNT`` unset.
With the header's scope empty (no household or account chosen) and no
provider tier answering, none of the 23 widgets the three advisor apps place
may answer ``demo``: the default ``account_id=demo`` is not a selection the
production backend can honour, so the widget is ``unavailable`` with a reason
in the headers and in its body's provenance fields.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

from fastapi.testclient import TestClient
from openbb_portfolio_intel.providers.retrofit import _TIER_CALLS
from openbb_portfolio_intel.widget_backend import (
    provenance as pv,
    widgets_endpoints,
)
from openbb_portfolio_intel.widget_backend.main import app

_BACKEND = Path(__file__).resolve().parents[2] / (
    "openbb_portfolio_intel/widget_backend"
)
_WIDGETS: dict[str, Any] = json.loads(
    (_BACKEND / "widgets.json").read_text(encoding="utf-8")
)
_CLIENT = TestClient(app, raise_server_exceptions=False)

#: The 23 advisor widgets with a source-declared demo/sample path.
ADVISOR_WIDGETS = (
    "pi_xray_sector",
    "pi_xray_country",
    "pi_lookthrough_top25",
    "pi_concentration_gauge",
    "pi_event_calendar",
    "pi_risk_dashboard",
    "pi_risk_vol_chart",
    "pi_paper_ticket",
    "pi_paper_blotter",
    "pi_paper_performance",
    "pi_paper_perf_kpis",
    "pi_whatif_card",
    "pi_brinson_attribution",
    "pi_news_ribbon",
    "pi_alerts_panel",
    "pi_backtest_button",
    "pi_equity_profile_header",
    "pi_equity_key_stats",
    "pi_equity_financial_charts",
    "pi_institutional_ownership",
    "pi_insider_trading",
    "pi_charting",
    "pi_peer_multiples",
)

_REAL_CONNECT = socket.socket.connect


def _local_only_connect(sock: socket.socket, address: Any) -> Any:
    host, port = (address[0], address[1]) if isinstance(address, tuple) else ("", 0)
    if host not in ("127.0.0.1", "::1", "localhost") or port in (3306, 33060):
        raise ConnectionRefusedError("network blocked in hermetic test")
    return _REAL_CONNECT(sock, address)


@pytest.fixture(autouse=True)
def _production_posture(monkeypatch, tmp_path: Path) -> Iterator[None]:
    """Demo off, no demo account, no provider tier, no network or MySQL."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("PI_DEMO_MODE", "off")
    monkeypatch.delenv("PI_ALLOW_DEMO_ACCOUNT", raising=False)
    monkeypatch.setenv("PI_PAPER_ENGINE", "sqlite")
    monkeypatch.setenv("PI_PAPER_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("PI_SNAPSHOT_ENGINE", "sqlite")
    monkeypatch.setenv("PI_SNAPSHOT_DB", str(tmp_path / "snapshots.db"))
    monkeypatch.setattr(widgets_endpoints, "_SNAPSHOT_STORE_CACHE", None)
    monkeypatch.setattr(socket.socket, "connect", _local_only_connect)
    saved = dict(_TIER_CALLS)
    _TIER_CALLS.clear()
    try:
        yield
    finally:
        _TIER_CALLS.clear()
        _TIER_CALLS.update(saved)


def _defaults(widget: dict[str, Any]) -> dict[str, str]:
    """Return the app layout's default params, header scope left empty."""
    params = {
        p["paramName"]: p["value"]
        for p in widget.get("params", [])
        if p.get("value") not in (None, "")
    }
    for name in ("owner", "account"):
        params.pop(name, None)
    return params


def _body_states(body: Any) -> set[str]:
    """Collect every provenance state the body itself declares."""
    states: set[str] = set()
    if isinstance(body, list):
        for row in body:
            if isinstance(row, dict):
                if "data_state" in row:
                    states.add(str(row["data_state"]))
                if row.get("label") == pv.DATA_STATE_LABEL:
                    match = pv.METRIC_STATE_RE.match(str(row.get("value", "")))
                    if match:
                        states.add(match.group(1).lower())
    elif isinstance(body, dict):
        meta = (body.get("layout") or {}).get("meta") or {}
        if "state" in meta:
            states.add(str(meta["state"]))
    elif isinstance(body, str):
        states.update(m.lower() for m in pv.MARKDOWN_STATE_RE.findall(body))
    return states


def test_the_23_widgets_are_in_the_catalogue() -> None:
    """The audit list names real widgets (a rename would hide a regression)."""
    assert len(ADVISOR_WIDGETS) == len(set(ADVISOR_WIDGETS)) == 23
    assert not [w for w in ADVISOR_WIDGETS if w not in _WIDGETS]


@pytest.mark.parametrize("widget_id", ADVISOR_WIDGETS)
def test_demo_off_empty_scope_never_answers_demo(widget_id: str) -> None:
    """No advisor widget answers ``demo`` in the production posture."""
    widget = _WIDGETS[widget_id]
    response = _CLIENT.get(
        "/" + widget["endpoint"].lstrip("/"), params=_defaults(widget)
    )
    assert response.status_code == 200, response.text[:200]
    state = response.headers.get(pv.STATE_HEADER)
    assert state is not None, "every widget publishes its state header"
    assert state != pv.DataState.DEMO.value
    assert response.headers.get(pv.SOURCE_HEADER) != pv.STUB
    assert response.headers.get(pv.AS_OF_HEADER)
    try:
        body = response.json()
    except ValueError:
        body = response.text
    assert pv.DataState.DEMO.value not in _body_states(body)
    assert _body_states(body) <= {state}, "body and headers agree"


@pytest.mark.parametrize("widget_id", ADVISOR_WIDGETS)
def test_demo_off_raw_rows_never_answer_demo(widget_id: str) -> None:
    """Chart widgets' raw rows carry the same non-demo state."""
    widget = _WIDGETS[widget_id]
    has_raw = any(p.get("paramName") == "raw" for p in widget.get("params", []))
    if not has_raw and widget.get("type") != "chart":
        pytest.skip("not a chart widget")
    response = _CLIENT.get(
        "/" + widget["endpoint"].lstrip("/"),
        params={**_defaults(widget), "raw": "true"},
    )
    assert response.status_code == 200
    body = response.json()
    if isinstance(body, list):
        assert pv.DataState.DEMO.value not in {
            str(r.get("data_state")) for r in body if isinstance(r, dict)
        }


def test_account_id_demo_is_not_an_explicit_selection_without_the_demo_account() -> (
    None
):
    """``account_id=demo`` only selects the demo book when the account exists."""
    assert not pv.explicit_demo({"account_id": "demo"})
    assert not pv.explicit_demo({"basket_id": "demo"})


def test_explicit_demo_still_honoured_when_the_demo_account_is_allowed(
    monkeypatch,
) -> None:
    """Tests and onboarding (``PI_ALLOW_DEMO_ACCOUNT``) keep the explicit book."""
    monkeypatch.setenv("PI_ALLOW_DEMO_ACCOUNT", "1")
    assert pv.explicit_demo({"account_id": "demo"})
    assert not pv.explicit_demo({"account_id": "other"})

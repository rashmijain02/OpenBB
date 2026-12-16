"""Brinson attribution never serves its fixture in production (#1537).

The real Brinson build (selected scope vs the 60/40 blend's sector weights and
returns) has no benchmark sector source yet, so the owner-approved fallback
applies: ``/pi/attribution`` serves the synthetic fixture only under
``PI_DEMO_MODE=only`` (onboarding and tests). In production (``fallback`` or
``off``) it is ``unavailable`` with a reason and carries no fixture values.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from fastapi.testclient import TestClient
from openbb_portfolio_intel.analytics.attribution import verify_sums_to_active_return
from openbb_portfolio_intel.analytics.attribution_engine import build_from_arrays
from openbb_portfolio_intel.widget_backend.main import app

_CLIENT = TestClient(app)
_URL = "/pi/attribution?window=1Y&benchmark_symbol=SPY"


@pytest.mark.parametrize("mode", ["fallback", "off"])
def test_production_modes_refuse_the_fixture(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """``fallback`` and ``off`` are production: no fixture rows, a reason."""
    monkeypatch.setenv("PI_DEMO_MODE", mode)
    rows = _CLIENT.get(_URL + "&raw=true").json()
    assert len(rows) == 1
    assert rows[0]["data_state"] == "unavailable"
    assert "#1537" in rows[0]["message"]
    assert "sector" not in rows[0]

    response = _CLIENT.get(_URL)
    assert response.headers["x-pi-data-state"] == "unavailable"
    figure = response.json()
    assert figure["layout"]["meta"]["state"] == "unavailable"
    assert "#1537" in figure["layout"]["meta"]["reason"]
    assert all(not trace.get("y") for trace in figure["data"])


def test_demo_only_mode_still_serves_the_labelled_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``PI_DEMO_MODE=only`` keeps the synthetic book, labelled demo."""
    monkeypatch.setenv("PI_DEMO_MODE", "only")
    rows = _CLIENT.get(_URL + "&raw=true").json()
    assert rows and rows[0]["sector"] == "S0"
    assert {row["data_state"] for row in rows} == {"demo"}


def test_hand_checked_two_sector_case_sums_to_active_return() -> None:
    """Hand-computed Brinson-Fachler: A + S + I equals R_p - R_b.

    w_p = (0.6, 0.4), w_b = (0.5, 0.5), r_p = (10%, 2%), r_b = (8%, 4%).
    R_p = 6.8%, R_b = 6.0%, active = 0.8%.
    Allocation  (w_p - w_b)(r_b - R_b): 0.1*0.02 + (-0.1)(-0.02) = 0.4%.
    Selection   w_b (r_p - r_b):        0.5*0.02 + 0.5*(-0.02)   = 0.0%.
    Interaction (w_p - w_b)(r_p - r_b): 0.1*0.02 + (-0.1)(-0.02) = 0.4%.
    """
    wf = build_from_arrays(
        ["A", "B"],
        [0.6, 0.4],
        [0.5, 0.5],
        [0.10, 0.02],
        [0.08, 0.04],
        window="1Y",
        benchmark_symbol="SPY",
    )
    by = {row.sector: row for row in wf.rows}
    assert by["A"].allocation == pytest.approx(0.002)
    assert by["B"].allocation == pytest.approx(0.002)
    assert by["A"].selection == pytest.approx(0.01)
    assert by["B"].selection == pytest.approx(-0.01)
    assert by["A"].interaction == pytest.approx(0.002)
    assert by["B"].interaction == pytest.approx(0.002)
    assert wf.portfolio_return == pytest.approx(0.068)
    assert wf.benchmark_return == pytest.approx(0.06)
    effects = sum(r.allocation + r.selection + r.interaction for r in wf.rows)
    assert effects == pytest.approx(0.008)
    assert effects == pytest.approx(wf.portfolio_return - wf.benchmark_return)
    verify_sums_to_active_return(wf)

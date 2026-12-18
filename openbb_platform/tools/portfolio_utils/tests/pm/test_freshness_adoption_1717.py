"""PM rollup and goals adopt the shared freshness rule (#1717, follow-up of #1691).

The rollup holding status and the goals manual-asset status come from
:func:`portfolio_utils.portfolio_db.freshness.classify` with
:func:`~portfolio_utils.portfolio_db.freshness.cadence_thresholds`; neither
module keeps its own ``age > cadence`` comparison. Values never change: only
the freshness label may, and only for future-dated data (now ``unknown``).
Pure, in-memory fixtures; nothing here touches a database.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest
from portfolio_utils.pm import goals, rollup
from portfolio_utils.pm.rollup import Inputs, Position
from portfolio_utils.portfolio_db import freshness

BROKERAGE = "Brokerage ****0001"  # cadence 30
IRA = "IRA ****0002"  # no cadence: rollup default (7 days)
SNAPSHOT = date(2026, 6, 1)


def _day(offset: int) -> str:
    return (SNAPSHOT + timedelta(days=offset)).isoformat()


def _config() -> dict[str, list[dict[str, Any]]]:
    return {
        "account": [
            {"label": BROKERAGE, "tax_type": "taxable", "cadence_days": 30},
            {"label": IRA, "tax_type": "tax_deferred"},
        ],
        "holding_map": [
            {"symbol": "VTI", "goal": "Retirement"},
            {"symbol": "BND", "goal": "Retirement"},
            {"symbol": "AAPL", "goal": "Home"},
        ],
        "profile": [{"name": "Balanced", "mix": {"equity": 60, "bonds": 40}}],
        "manual_balance": [
            {
                "label": "Old plan ****0006",
                "category": "asset",
                "balance": 1000.0,
                "balance_date": _day(0),
                "cadence_days": 10,
            },
            {
                "label": "529 plan ****0007",
                "category": "asset",
                "balance": 800.0,
                "balance_date": _day(0),
            },
        ],
        "goal": [
            {
                "name": "Retirement",
                "priority": 1,
                "target_amount": 5000.0,
                "target_date": "2036-07-01",
                "monthly_contribution": 10.0,
                "profile": "Balanced",
                "funding_assets": ["Old plan ****0006"],
            },
            {
                "name": "Home",
                "priority": 2,
                "target_amount": 900.0,
                "target_date": "2030-01-01",
                "profile": "Balanced",
                "funding_assets": ["529 plan ****0007"],
            },
        ],
    }


def _inputs(as_of: str, snapshot: str | None = None) -> Inputs:
    snap = snapshot or _day(0)
    return Inputs(
        as_of=as_of,
        positions=[
            Position(BROKERAGE, "VTI", 600.0, 1, snap),
            Position(IRA, "BND", 400.12, 1, snap),
            Position(BROKERAGE, "AAPL", 200.0, 1, snap),
        ],
        positions_as_of=snap,
        config=_config(),
        config_version=1,
        config_as_of=_day(0),
    )


def _documents(as_of: str, snapshot: str | None = None) -> dict[str, Any]:
    inputs = _inputs(as_of, snapshot)
    built = rollup.build(inputs, "goal")
    return {
        "rollup": {
            dim: built.pivot(dim).as_dict() for dim in ("goal", "account", "tag")
        },
        "holdings": [h.status for h in built.holdings],
        "goals": goals.evaluate(inputs, built).rows(),
    }


# -- the pre-#1717 comparisons, kept only as the test oracle -------------------------
def _legacy_holding_status(pos, account, as_of):
    if pos.status != "ok":
        return pos.status
    if pos.value is None:
        return "unknown"
    cadence = (account or {}).get("cadence_days") or rollup.DEFAULT_STALE_DAYS
    age = (date.fromisoformat(as_of) - date.fromisoformat(pos.as_of[:10])).days
    return "stale" if age > cadence else "ok"


def _legacy_asset_value(entry, as_of):
    day = str(entry.get("balance_date", ""))
    if "balance" not in entry or not day or day > as_of:
        return None, "unknown"
    age = (date.fromisoformat(as_of) - date.fromisoformat(day)).days
    cadence = int(entry.get("cadence_days", goals.MANUAL_CADENCE_DAYS))
    return float(entry["balance"]), "stale" if age > cadence else "ok"


def _legacy_documents(monkeypatch, as_of: str, snapshot: str | None = None):
    with monkeypatch.context() as patch:
        patch.setattr(rollup, "_holding_status", _legacy_holding_status)
        patch.setattr(goals, "_asset_value", _legacy_asset_value)
        return _documents(as_of, snapshot)


def _strip(doc: Any) -> Any:
    """Drop every status/freshness label, keep every value."""
    if isinstance(doc, dict):
        return {
            k: _strip(v)
            for k, v in doc.items()
            if k not in ("status", "data_status", "config_status", "holdings")
        }
    if isinstance(doc, list):
        return [_strip(v) for v in doc]
    return doc


# Ages straddle every boundary: 7/8 (IRA default), 10/11 (Old plan), 30/31 and
# 61 (brokerage warn and escalate), 366/367 (529 plan default).
AGES = (0, 7, 8, 10, 11, 30, 31, 61, 62, 366, 367)


@pytest.mark.parametrize("age", AGES)
def test_values_and_labels_byte_identical_to_legacy(monkeypatch, age):
    as_of = _day(age)
    legacy = json.dumps(_legacy_documents(monkeypatch, as_of), sort_keys=True)
    adopted = json.dumps(_documents(as_of), sort_keys=True)
    assert adopted.encode() == legacy.encode()


def test_future_dated_snapshot_changes_labels_only(monkeypatch):
    as_of, snapshot = _day(0), _day(3)  # positions dated after the as-of date
    legacy = _legacy_documents(monkeypatch, as_of, snapshot)
    adopted = _documents(as_of, snapshot)
    assert (
        json.dumps(_strip(adopted), sort_keys=True).encode()
        == json.dumps(_strip(legacy), sort_keys=True).encode()
    )
    assert legacy["holdings"] == ["ok", "ok", "ok"]  # the old bug: future = fresh
    assert adopted["holdings"] == ["unknown", "unknown", "unknown"]
    assert adopted["rollup"]["goal"]["total_value"] == 1200.12


# -- the shared rule is the only comparison -----------------------------------------
@pytest.mark.parametrize(
    ("cadence", "age", "status"),
    [
        (30, 30, "ok"),
        (30, 31, "stale"),  # warn
        (30, 61, "stale"),  # escalate: still "stale" on the PM surfaces
        (None, 7, "ok"),
        (None, 8, "stale"),
        (30, -1, "unknown"),  # future-dated: never fresh
    ],
)
def test_rollup_holding_status_uses_shared_rule(monkeypatch, cadence, age, status):
    calls = []
    real = freshness.classify

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(freshness, "classify", spy)
    pos = Position(BROKERAGE, "VTI", 1.0, 1, _day(0))
    account = {"label": BROKERAGE, "cadence_days": cadence}
    assert rollup._holding_status(pos, account, _day(age)) == status
    days = cadence or rollup.DEFAULT_STALE_DAYS
    assert calls == [
        dict(zip(("warn_after", "escalate_after"), freshness.cadence_thresholds(days)))
    ]


@pytest.mark.parametrize(
    ("age", "status"),
    [(10, "ok"), (11, "stale"), (21, "stale"), (-1, "unknown")],
)
def test_goals_asset_status_uses_shared_rule(monkeypatch, age, status):
    calls = []
    real = freshness.classify

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(freshness, "classify", spy)
    entry = {"balance": 5.0, "balance_date": _day(0), "cadence_days": 10}
    value, label = goals._asset_value(entry, _day(age))
    assert label == status
    # A future-dated balance stays unknown with no value (unchanged behaviour).
    assert value == (None if age < 0 else 5.0)
    if age >= 0:
        assert calls and calls[0]["warn_after"] == freshness.cadence_thresholds(10)[0]

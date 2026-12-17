"""Fidelity connection panel on the advisor app (#1566, FS-025): placement and AI.

The panel's widgets come from the import-wizard backend. This checks that
they sit on Accounts and Settings & Health, that the mapping review is never
requested by the agent, and that the status row reaches a model only as the
D5 allowlist. Synthetic canaries only.
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import apps, privacy  # noqa: E402

STATUS_ROW = {
    "source": "Fidelity via SnapTrade - read-only; data may be delayed",
    "provider": "snaptrade",
    "read_only": True,
    "configured": True,
    "connection_state": "connected",
    "blocked": False,
    "blocked_reason": None,
    "policy_epoch": 4,
    "queued_jobs": 0,
    "last_successful_retrieval_at": "2026-12-16T10:00:00Z",
    "last_successful_publication_at": "2026-12-15T09:00:00Z",
    "freshness": "fresh",
    "error_category": "none",
    "coverage_complete": 3,
    "coverage_incomplete": 1,
    "approved_accounts": 2,
    "excluded_accounts": 1,
    "operational_counts": {
        "sync_runs": 4,
        "failed_sync_runs": 1,
        "pending_review_items": 1,
    },
    # Canaries a regression could add to the row:
    "total_value": 8675309.17,
    "account_number": "Z99887766",
}


def _tab(app_name: str, tab_name: str) -> list[str]:
    for app_ in apps.build_apps():
        if app_["name"] == app_name:
            for tab in app_["tabs"].values():
                if tab["name"] == tab_name:
                    return [i["i"] for i in tab["layout"]]
    raise AssertionError(f"{app_name}/{tab_name} missing")


def test_panel_sits_on_accounts_and_settings() -> None:
    accounts = _tab("Personal Financial Advisor", "Accounts")
    settings = _tab("Personal Financial Advisor", "Settings & Health")
    assert {"snaptrade_status", "snaptrade_accounts"} <= set(accounts)
    assert "snaptrade_status" in settings
    assert "snaptrade_accounts" not in settings
    for wid in ("snaptrade_status", "snaptrade_accounts"):
        assert apps.REAL[wid].backend == apps.IMPORT


def test_layout_fingerprint_covers_the_panel() -> None:
    manifest = json.loads(apps.LAYOUT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest == apps.layout_manifest()
    assert manifest["widgets"]["snaptrade_accounts"] == "import"


def test_mapping_review_is_denied_before_retrieval() -> None:
    assert privacy.denied_before_retrieval("snaptrade_accounts")
    assert not privacy.denied_before_retrieval("snaptrade_status")


def test_status_table_row_reaches_a_model_as_the_allowlist_only() -> None:
    summary = privacy.status_summary([STATUS_ROW])
    assert summary == {
        "provider": "snaptrade",
        "read_only": True,
        "configured": True,
        "last_successful_retrieval_at": "2026-12-16T10:00:00Z",
        "last_successful_publication_at": "2026-12-15T09:00:00Z",
        "error_category": "none",
        "operational_counts": {
            "sync_runs": 4,
            "failed_sync_runs": 1,
            "pending_review_items": 1,
        },
    }
    text = json.dumps(summary)
    assert "8675309.17" not in text and "Z99887766" not in text


@pytest.mark.parametrize("payload", [[STATUS_ROW, STATUS_ROW], [], ["x"]])
def test_other_lists_yield_nothing(payload) -> None:
    assert not privacy.status_summary(payload)


def test_screen_reduces_the_panel_status_and_drops_the_review() -> None:
    received = [
        {"widget_id": "snaptrade_status", "data": [STATUS_ROW]},
        {
            "widget_id": "snaptrade_accounts",
            "data": [{"account": "Fidelity Individual ****1234"}],
        },
    ]
    allowed, excluded = privacy.screen(received)
    assert excluded == ["snaptrade_accounts"]
    assert len(allowed) == 1 and "total_value" not in json.dumps(allowed)

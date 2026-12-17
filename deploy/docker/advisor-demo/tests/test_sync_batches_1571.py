"""API sync batch review on the advisor app (#1571, FS-030): placement and AI.

The ``snaptrade_sync_batches`` widget comes from the import-wizard backend. It
sits on Documents & Review next to (not inside) the upload widgets, and the
agent never requests it, like ``import_preview``. Synthetic canaries only.
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import apps, privacy  # noqa: E402

WID = "snaptrade_sync_batches"


def _tab(app_name: str, tab_id: str) -> list[str]:
    app = next(a for a in apps.build_apps() if a["name"] == app_name)
    tab = app["tabs"][tab_id]
    return [w["i"] for w in tab["layout"]]


def test_batches_sit_on_documents_and_review_apart_from_uploads() -> None:
    placed = _tab("Personal Financial Advisor", "documents")
    assert any(i.endswith(WID) for i in placed)
    assert WID not in apps.IMPORT_WIDGETS  # not one of the upload widgets


def test_batches_are_denied_before_retrieval() -> None:
    assert privacy.denied_before_retrieval(WID)
    assert not privacy.is_status_widget(WID)


def test_agent_excludes_batch_rows_whole() -> None:
    received = [
        {
            "widget_id": WID,
            "name": "API Sync Batches",
            "data": [{"account": "Fidelity ****9999", "rows": 3}],
        }
    ]
    allowed, excluded = privacy.screen(received)
    assert allowed == [] and excluded == [WID]
    assert "****9999" not in json.dumps(allowed)


def test_layout_manifest_lists_the_widget() -> None:
    assert (
        apps.layout_manifest()["widgets"][WID]
        == apps.BACKEND_PREFIX[apps.REAL[WID].backend]
    )

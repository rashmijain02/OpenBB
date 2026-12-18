"""Owner controls link on the advisor app (#1694): placement and AI exclusion.

The ``owner_controls`` markdown widget comes from the import-wizard backend
and links to the same-origin owner controls page. It sits on Settings &
Health only and is never requested by the agent. Synthetic checks only.
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import apps  # noqa: E402

WID = "owner_controls"


def _tab(tab_name: str) -> list[str]:
    for app_ in apps.build_apps():
        if app_["name"] == "Personal Financial Advisor":
            for tab in app_["tabs"].values():
                if tab["name"] == tab_name:
                    return [i["i"] for i in tab["layout"]]
    raise AssertionError(f"{tab_name} missing")


def test_owner_controls_sit_on_settings_and_health_only() -> None:
    assert WID in _tab("Settings & Health")
    for other in ("Overview", "Accounts", "Documents & Review"):
        assert WID not in _tab(other)
    assert apps.REAL[WID].backend == apps.IMPORT


def test_owner_controls_id_is_a_known_import_wizard_widget() -> None:
    ids = json.loads((Path(__file__).parent / "real_widget_ids.json").read_text())
    assert WID in ids[apps.IMPORT]


def test_layout_fingerprint_covers_owner_controls() -> None:
    manifest = json.loads(apps.LAYOUT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest == apps.layout_manifest()
    assert manifest["widgets"][WID] == "import"

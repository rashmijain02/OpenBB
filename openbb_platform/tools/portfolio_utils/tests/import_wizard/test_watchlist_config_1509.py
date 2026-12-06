"""Owner watchlist config kind and CSV import (AC-18 #1509, AC-02 pattern).

Synthetic fixtures only; the publish target is an isolated SQLite sandbox.
"""

# ruff: noqa: D103

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.importers import DOC_TYPES
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

FIX = Path(__file__).parent / "fixtures"
TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)
HOUSEHOLD = "synthetic-household"


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


def _upload(wizard: Wizard, data: bytes, doc_type: str, name: str, **kw) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner", doc_type=doc_type, filename=name, data=data, **kw
        )
    )
    return wizard.process(upload_id)


def _base_config(wizard: Wizard) -> None:
    data = (FIX / "household_config_synthetic.yaml").read_bytes()
    state = _upload(wizard, data, "config_yaml", "c.yaml")
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(state["upload_id"])


def test_watchlist_kind_accepts_optional_tags() -> None:
    schema = owner_config.KIND_SCHEMAS["watchlist"]
    good = {"symbol": "NVDA", "tags": ["ai", "semis"], "note": "momentum"}
    assert owner_config.check(schema, good) == ""
    assert owner_config.check(schema, {"symbol": "NVDA"}) == ""
    assert owner_config.check(schema, {"symbol": "NVDA", "tags": ["Bad Tag"]})
    too_many = {"symbol": "NVDA", "tags": [f"t{i}" for i in range(6)]}
    assert owner_config.check(schema, too_many)


def test_watchlist_csv_is_an_owner_doc_type() -> None:
    assert owner_config.CSV_KINDS["watchlist_csv"] == "watchlist"
    assert "watchlist_csv" in DOC_TYPES["owner"]


def test_watchlist_template_imports_with_tags(wizard: Wizard) -> None:
    _base_config(wizard)
    data = (TEMPLATES / "watchlist.csv").read_bytes()
    state = _upload(
        wizard, data, "watchlist_csv", "watchlist.csv", as_of=date(2026, 2, 1)
    )
    assert state["state"] == "blocked", state.get("reason")
    assert {r["values"]["kind"] for r in state["records"]} == {"watchlist"}
    wizard.accept(state["upload_id"])
    items = config_store.items_in_force(
        wizard.target, HOUSEHOLD, "2026-02-02", kind="watchlist"
    )
    payloads = {i["payload"]["symbol"]: i["payload"] for i in items}
    assert len(payloads) >= 3
    tagged = [p for p in payloads.values() if p.get("tags")]
    assert tagged and all(isinstance(p["tags"], list) for p in tagged)
    # Other kinds are carried over from v1.
    assert config_store.items_in_force(
        wizard.target, HOUSEHOLD, "2026-02-02", kind="profile"
    )


def test_watchlist_yaml_section_takes_tags(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["watchlist"] = [{"symbol": "AMD", "tags": ["semis"]}]
    state = _upload(
        wizard, yaml.safe_dump(tree, sort_keys=False).encode(), "config_yaml", "c.yaml"
    )
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(state["upload_id"])
    (item,) = config_store.items_in_force(
        wizard.target, HOUSEHOLD, "2026-12-01", kind="watchlist"
    )
    assert item["payload"] == {"symbol": "AMD", "tags": ["semis"]}


def test_watchlist_csv_with_bad_tag_is_quarantined(wizard: Wizard) -> None:
    _base_config(wizard)
    data = b"symbol,tags,note\nNVDA,AI Stocks,\n"
    state = _upload(
        wizard, data, "watchlist_csv", "watchlist.csv", as_of=date(2026, 2, 1)
    )
    assert state["state"] != "blocked"

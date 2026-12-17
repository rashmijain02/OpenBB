"""Export approval records the canonical lineage it approved (#1624, FR-049).

Also the ``canonical_state`` ``unknown`` fallback of ``ai_context`` (#1573
review). Synthetic fixtures only: the canonical store is the #1573 SQLite
stand-in and the export store is the #1516 sandbox. No MySQL, broker or
network access.
"""

# ruff: noqa: D103,F811,S608
# pylint: disable=redefined-outer-name,missing-function-docstring,unused-import

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import (
    advisor_canonical as ac,
    report_exports as rx,
)
from portfolio_utils.pm import canonical as pm_canonical

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from .test_advisor_canonical_1573 import (  # noqa: F401  (fixtures and helpers)
    _agent_privacy,
    _offline,
    balances,
    positions,
    reader,
)
from .test_networth_1496 import AS_OF, ROTH  # noqa: F401
from .test_report_exports_1516 import (  # noqa: F401  (pytest fixtures)
    APPROVE,
    AUTH,
    client,
    export_rows,
    files,
    request_export,
    run_id,
    wiz,
)


def _sub(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


# -- item 6: ai_context "unknown" fallback -------------------------------------------
@pytest.mark.parametrize("state", ["refreshing", "", "HIT", "miss; DROP"])
def test_ai_context_maps_an_unlisted_state_to_unknown(state) -> None:
    read = ac.AdvisorRead(provenance=pm_canonical.Provenance(state))
    ctx = ac.ai_context(read)
    assert ctx["canonical_state"] == "unknown"
    # and the agent allowlist keeps it (an unlisted state would be dropped)
    assert _agent_privacy().status_summary(ctx)["canonical_state"] == "unknown"


def test_ai_context_keeps_a_listed_state() -> None:
    read = ac.AdvisorRead(provenance=pm_canonical.Provenance("stale"))
    assert ac.ai_context(read)["canonical_state"] == "stale"


# -- lineage: generation ids ----------------------------------------------------------
def test_lineage_lists_the_valued_generations_dated_by_the_as_of(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    assert read.lineage()["generation_ids"] == ["g0", "g1"]
    early = reader(_sub(tmp_path, "e"), [positions(), balances()]).read(
        date(2026, 11, 1)
    )
    assert early.lineage()["generation_ids"] == []


def test_unverified_generation_is_not_in_the_lineage(tmp_path) -> None:
    read = reader(tmp_path, [positions(completeness="partial"), balances()]).read(AS_OF)
    assert read.lineage()["generation_ids"] == ["g1"]


def _sections(tmp_path, gens, view="networth"):
    read = reader(tmp_path, gens).read(AS_OF)
    rows = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    run = {"report_id": "r1", "view": view, "as_of": "2026-11-30"}
    spec = rx.VIEWS[view]
    catalog = {w: {"endpoint": f"e/{w}", "name": w} for w in spec.widgets}
    return rx.sections(run, catalog, lambda ep, p: rows)


def test_section_lineage_carries_generation_ids_and_coverage(tmp_path) -> None:
    secs = _sections(tmp_path, [positions(), balances()])
    lineage = secs[0]["lineage"]
    assert lineage["generation_ids"] == "g0, g1"
    assert "completeness=complete" in lineage["coverage"]
    assert "generation_no=1" in lineage["coverage"]
    assert lineage["as_of"] == "2026-11-28"
    for secret in ("100000", "2500", "VTI"):
        assert secret not in json.dumps(lineage)


def test_lineage_id_changes_when_a_generation_changes(tmp_path) -> None:
    one = rx.lineage_id(_sections(_sub(tmp_path, "a"), [positions(), balances()]))
    same = rx.lineage_id(_sections(_sub(tmp_path, "b"), [positions(), balances()]))
    other = rx.lineage_id(
        _sections(
            _sub(tmp_path, "c"), [positions(valid="2026-11-27 21:00:00"), balances()]
        )
    )
    assert len(one) == rx.LINEAGE_ID_LEN and one == same and one != other
    assert rx.lineage_id([{"widget_id": "w", "lineage": {}}]) == ""


def test_preview_shows_the_lineage_id(tmp_path) -> None:
    secs = _sections(tmp_path, [positions(), balances()])
    meta = {
        "report_id": "r1",
        "view": "networth",
        "report_type": "x",
        "as_of": "2026-11-30",
        "inputs": 1,
        "unresolved": 0,
    }
    text = rx.preview_markdown(meta, secs)
    assert f"**Lineage id:** {rx.lineage_id(secs)}" in text
    assert "generation_ids: g0, g1" in text


# -- approval -------------------------------------------------------------------------
def _canonical_fetch(tmp_path, gens):
    read = reader(tmp_path, gens).read(AS_OF)
    rows = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    return lambda endpoint, params: rows


def _catalog(view: str) -> dict:
    return {w: {"endpoint": f"e/{w}", "name": w} for w in rx.VIEWS[view].widgets}


def _approve(wiz, export_id, fetch, view, lineage=""):
    return rx.approve_export(
        wiz.store, wiz.target, export_id, "owner", _catalog(view), fetch, lineage
    )


def test_approval_records_the_previewed_lineage(client, wiz, tmp_path) -> None:
    rid = run_id(client, wiz)
    view = rx.run_info(wiz.target, rid)["view"]
    export_id = request_export(client, rid)
    fetch = _canonical_fetch(tmp_path, [positions(), balances()])
    expected = rx.lineage_id(
        rx.sections(rx.run_info(wiz.target, rid), _catalog(view), fetch)
    )
    out = _approve(wiz, export_id, fetch, view, expected)
    assert out["state"] == rx.APPROVED and out["lineage_id"] == expected
    lineage = next(iter(out["lineage"].values()))
    assert lineage["generation_ids"] == "g0, g1" and lineage["as_of"] == "2026-11-28"
    assert "completeness=complete" in lineage["coverage"]
    # the file whose hash the approval records carries the same lineage
    data = (Path(wiz.store.root) / "exports" / f"{out['sha256']}.csv").read_text()
    assert f"lineage_id,{expected}" in data
    assert '_lineage.generation_ids,"g0, g1"' in data


@pytest.mark.parametrize("given", ["", "0" * rx.LINEAGE_ID_LEN])
def test_approval_refuses_an_unpreviewed_or_changed_lineage(
    client, wiz, tmp_path, given
) -> None:
    rid = run_id(client, wiz)
    view = rx.run_info(wiz.target, rid)["view"]
    export_id = request_export(client, rid)
    fetch = _canonical_fetch(tmp_path, [positions(), balances()])
    with pytest.raises(rx.ExportError) as err:
        _approve(wiz, export_id, fetch, view, given)
    assert err.value.status == 409
    # still pending: nothing claimed, no file written
    assert [r[1] for r in export_rows(wiz)] == [rx.PENDING]
    assert files(wiz) == []


def test_approval_after_the_data_changed_is_refused(client, wiz, tmp_path) -> None:
    rid = run_id(client, wiz)
    run = rx.run_info(wiz.target, rid)
    export_id = request_export(client, rid)
    seen = _canonical_fetch(_sub(tmp_path, "a"), [positions(), balances()])
    previewed = rx.lineage_id(rx.sections(run, _catalog(run["view"]), seen))
    # a newer publication: one more accepted generation
    moved = _canonical_fetch(
        _sub(tmp_path, "b"), [positions(), balances(), positions("a2", ROTH)]
    )
    with pytest.raises(rx.ExportError) as err:
        _approve(wiz, export_id, moved, run["view"], previewed)
    assert err.value.status == 409


def test_csv_only_export_needs_no_lineage_id(client, wiz) -> None:
    rid = run_id(client, wiz)
    export_id = request_export(client, rid)
    res = client.post(APPROVE, json={"export_id": export_id}, headers=AUTH)
    assert res.status_code == 200, res.text
    assert "lineage_id" not in res.json()


def test_approve_route_passes_the_lineage_id(client, wiz, monkeypatch) -> None:
    seen = {}

    def fake(*args):
        seen["lineage"] = args[-1]
        return {"state": rx.APPROVED}

    monkeypatch.setattr(rx, "approve_export", fake)
    res = client.post(
        APPROVE,
        json={"export_id": "EXP-0000000000000000", "lineage_id": "abc"},
        headers=AUTH,
    )
    assert res.status_code == 200 and seen["lineage"] == "abc"


def test_file_is_rendered_from_the_checked_read_not_a_second_one(
    client, wiz, tmp_path
) -> None:
    rid = run_id(client, wiz)
    run = rx.run_info(wiz.target, rid)
    export_id = request_export(client, rid)
    first = _canonical_fetch(_sub(tmp_path, "a"), [positions(), balances()])
    later = _canonical_fetch(
        _sub(tmp_path, "b"), [positions(), balances(), positions("a2", ROTH)]
    )
    widgets = len(rx.VIEWS[run["view"]].widgets)
    calls = []

    def fetch(endpoint, params):  # the data moves after one full read
        calls.append(endpoint)
        return (first if len(calls) <= widgets else later)(endpoint, params)

    approved = rx.lineage_id(rx.sections(run, _catalog(run["view"]), first))
    out = _approve(wiz, export_id, fetch, run["view"], approved)
    data = (Path(wiz.store.root) / "exports" / f"{out['sha256']}.csv").read_text()
    assert '_lineage.generation_ids,"g0, g1"' in data
    assert len(calls) == widgets  # one read: checked and written


def test_second_approval_says_already_decided(client, wiz, tmp_path) -> None:
    rid = run_id(client, wiz)
    run = rx.run_info(wiz.target, rid)
    export_id = request_export(client, rid)
    fetch = _canonical_fetch(tmp_path, [positions(), balances()])
    approved = rx.lineage_id(rx.sections(run, _catalog(run["view"]), fetch))
    _approve(wiz, export_id, fetch, run["view"], approved)
    with pytest.raises(rx.ExportError, match="already decided") as err:
        _approve(wiz, export_id, fetch, run["view"], "")
    assert err.value.status == 409

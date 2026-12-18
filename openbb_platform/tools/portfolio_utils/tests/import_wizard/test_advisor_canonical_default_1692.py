"""Advisor widgets read the canonical source by default (#1692).

Parity audit (#1687) section 6 item 4: canonical is the default source of the
advisor readers, the legacy register is an explicit fallback, and the widgets
show the shared freshness class (#1691), ``cache_state`` and ``warnings[]``
with one status message for the empty states. Synthetic fixtures only (the
SQLite stand-in of :mod:`.test_advisor_canonical_1573`); no MySQL, broker or
network access.
"""

# ruff: noqa: D103,F811
# pylint: disable=redefined-outer-name,missing-function-docstring,unused-import

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard import (
    advisor_canonical as ac,
    networth,
    widgets,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.pm import canonical as pm_canonical

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from .test_advisor_canonical_1573 import (
    NOW,
    OWNER,
    PATHS,
    TS,
    balances,
    positions,
    store,
)
from .test_networth_1496 import (  # noqa: F401  (pytest fixtures)
    AS_OF,
    AUTH,
    household,
    wizard,
)

OWNER_ID = "00000000-0000-4000-8000-000000000001"
CONFIGURED = {
    pm_canonical.OWNER_ENV: OWNER_ID,
    "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
    "PDP_PORTFOLIO_DB_PORT": "1",
    "PDP_PORTFOLIO_DB_USER": "nobody",
    "PDP_PORTFOLIO_DB_PASSWORD": "x",
    "PDP_PORTFOLIO_DB_NAME": "openbb_portfolio_demo",
}
RETRIEVED = datetime.fromisoformat(TS)


@pytest.fixture(autouse=True)
def _offline(request, monkeypatch):
    """FS-006 socket block + temp HOME + dead DB; no flag, no PDP settings."""
    request.getfixturevalue("isolated_network_and_db")
    monkeypatch.delenv(ac.ENABLE_ENV, raising=False)
    for name in ac.CONFIG_ENVS:
        monkeypatch.delenv(name, raising=False)


def reader(tmp_path, gens, now=NOW) -> ac.AdvisorCanonical:
    source = pm_canonical.CanonicalPositions(
        store(tmp_path, gens), OWNER, clock=lambda: now
    )
    return ac.AdvisorCanonical(source)


def codes(read: ac.AdvisorRead) -> list[str]:
    return [w["code"] for w in read.warnings]


# -- default source -------------------------------------------------------------------
def test_unset_flag_with_pdp_settings_reads_canonical() -> None:
    assert ac.mode(CONFIGURED) == ac.MODE_AUTO
    assert ac.enabled(CONFIGURED) is True
    assert ac.fallback_state(CONFIGURED) is None


def test_unset_flag_without_pdp_settings_is_a_labelled_legacy_fallback() -> None:
    assert ac.enabled({}) is False
    assert ac.fallback_state({}) == ac.NOT_CONFIGURED


@pytest.mark.parametrize("value", ["0", "false", "off", "legacy"])
def test_explicit_legacy_flag_is_the_documented_fallback(value) -> None:
    env = {**CONFIGURED, ac.ENABLE_ENV: value}
    assert ac.mode(env) == ac.MODE_LEGACY
    assert ac.enabled(env) is False
    assert ac.fallback_state(env) is None  # byte for byte, no label


def test_partial_pdp_settings_fail_closed_never_a_fallback() -> None:
    env = {pm_canonical.OWNER_ENV: OWNER_ID}
    assert ac.enabled(env) is True
    with pytest.raises(pm_canonical.CanonicalConfigError):
        ac.from_env(env)


@pytest.mark.parametrize("value", ["onn", " ON ", "TRUE"])
def test_unrecognised_or_padded_flag_fails_closed(
    value, household, monkeypatch
) -> None:
    # an unknown value is "on", never the unlabelled legacy fallback
    assert ac.mode({ac.ENABLE_ENV: value}) == ac.MODE_ON
    monkeypatch.setenv(ac.ENABLE_ENV, value)
    monkeypatch.setenv(pm_canonical.OWNER_ENV, OWNER_ID)  # incomplete settings
    client = TestClient(create_app(household))
    for path in PATHS:
        assert client.get(path, headers=AUTH).status_code == 503


@pytest.mark.parametrize("name", ["PDP_PORTFOLIO_DB_TLS", "PDP_PORTFOLIO_DB_TLS_CA"])
def test_tls_setting_alone_counts_as_configured(name) -> None:
    env = {name: "verify"}
    assert ac.enabled(env) is True and ac.fallback_state(env) is None


def test_unset_flag_with_partial_settings_is_503(household, monkeypatch) -> None:
    monkeypatch.setenv(pm_canonical.OWNER_ENV, OWNER_ID)
    client = TestClient(create_app(household))
    for path in PATHS:
        assert client.get(path, headers=AUTH).status_code == 503


def test_unset_flag_with_settings_serves_canonical_rows(
    tmp_path, household, monkeypatch
) -> None:
    adv = reader(tmp_path, [positions(), balances()])
    for name, value in CONFIGURED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ac, "from_env", lambda env=None: adv)
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    cards = client.get(PATHS[0], params=params, headers=AUTH).json()
    assert cards[0]["provenance"]["cache_state"] == "hit"
    assert all(c[ai_privacy.CLASSIFICATION_KEY] == "private_no_model" for c in cards)
    manifest = widgets.widgets_manifest()
    assert all(manifest[w]["disableRetrievalForCopilot"] for w in ac.WIDGET_IDS)


def test_not_configured_routes_keep_legacy_values_and_say_so(household) -> None:
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    cards = client.get(PATHS[0], params=params, headers=AUTH).json()
    legacy = jsonable_encoder(
        networth.kpi_cards(networth.compute(household.target, AS_OF))
    )
    assert [c["value"] for c in cards] == [c["value"] for c in legacy]
    for card in cards:
        assert card["cache_state"] == ac.NOT_CONFIGURED
        assert card["warnings"] == "canonical_not_configured"
        assert ai_privacy.CLASSIFICATION_KEY not in card  # not canonical facts
    fig = client.get(PATHS[1], params=params, headers=AUTH).json()
    assert fig["cache_state"] == ac.NOT_CONFIGURED
    assert fig["state_message"] == ac.status_message(ac.NOT_CONFIGURED)
    text = client.get(PATHS[2], params=params, headers=AUTH).text
    assert ac.status_message(ac.NOT_CONFIGURED) in text
    assert ai_privacy.TEXT_MARKER not in text
    health = client.get(PATHS[3], params=params, headers=AUTH).json()
    assert all(h["cache_state"] == ac.NOT_CONFIGURED for h in health)
    manifest = widgets.widgets_manifest()
    assert not any(manifest[w].get("disableRetrievalForCopilot") for w in ac.WIDGET_IDS)


def test_explicit_legacy_routes_are_byte_for_byte(household, monkeypatch) -> None:
    monkeypatch.setenv(ac.ENABLE_ENV, "legacy")
    for name, value in CONFIGURED.items():
        monkeypatch.setenv(name, value)
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    kpis = client.get(PATHS[0], params=params, headers=AUTH)
    expected = networth.kpi_cards(networth.compute(household.target, AS_OF))
    assert kpis.content == JSONResponse(jsonable_encoder(expected)).body


# -- freshness and warnings (shared rule, #1691) --------------------------------------
def test_fresh_read_has_a_freshness_class_and_no_warnings(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    assert (read.freshness, read.cache_state, codes(read)) == ("fresh", "hit", [])


def test_read_at_the_warn_boundary_is_stale_with_a_warning(tmp_path) -> None:
    now = RETRIEVED + timedelta(hours=36)  # inclusive boundary
    read = reader(tmp_path, [positions(), balances()], now).read(AS_OF)
    assert (read.freshness, read.cache_state, codes(read)) == (
        "warn",
        "stale",
        ["stale"],
    )


def test_read_past_72_hours_escalates(tmp_path) -> None:
    now = RETRIEVED + timedelta(hours=72)  # Dec 1: read at that day, not before
    read = reader(tmp_path, [positions(), balances()], now).read(now.date())
    assert read.freshness == "escalate"
    assert codes(read) == ["stale", "stale_escalated"]


def test_the_oldest_retrieval_sets_the_class(tmp_path) -> None:
    now = RETRIEVED + timedelta(hours=72)
    newer = (RETRIEVED + timedelta(hours=60)).isoformat(sep=" ")  # 12 h: fresh
    gens = [positions(), balances(valid=newer)]
    read = reader(tmp_path, gens, now).read(now.date())
    assert read.freshness == "escalate"  # never the freshest generation's class


def test_historical_read_has_no_freshness_class(tmp_path) -> None:
    now = RETRIEVED + timedelta(days=30)
    read = reader(tmp_path, [positions(), balances()], now).read(AS_OF)
    assert read.freshness is None and "stale" not in codes(read)


def test_rolled_back_partial_and_unmapped_reach_the_warnings(tmp_path) -> None:
    gens = [
        positions(completeness="partial"),
        balances(),
        positions("a9", None),
    ]
    adv = reader(tmp_path, gens)
    conn = sqlite3.connect(str(tmp_path / "canonical.sqlite"))
    conn.execute(  # a newer generation of a1 positions: g0 is in force by rollback
        "INSERT INTO canonical_generations VALUES (?,?,?,?,?,?,?)",
        ("g9", OWNER, "a1", "positions", 2, "s0", 0),
    )
    conn.commit()
    conn.close()
    read = adv.read(AS_OF)
    assert codes(read) == ["rolled_back", "incomplete_generation", "unmapped_accounts"]


def test_legacy_import_generation_warns_legacy_unverified(tmp_path) -> None:
    gens = [positions(kind="csv_legacy", completeness="legacy_unverified")]
    read = reader(tmp_path, gens).read(AS_OF)
    assert "legacy_unverified" in codes(read)


def test_rows_figure_and_markdown_show_freshness_and_warnings(tmp_path) -> None:
    now = RETRIEVED + timedelta(hours=40)
    read = reader(tmp_path, [positions(), balances()], now).read(AS_OF)
    rows = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    assert (rows[0]["freshness"], rows[0]["warnings"]) == ("warn", "stale")
    prov = rows[0]["provenance"]
    assert prov["freshness"] == "warn"
    assert prov["warnings"] == read.warnings and prov["warnings"][0]["message"]
    fig = ac.label_figure({"data": []}, read)
    assert (fig["freshness"], fig["warnings"]) == ("warn", "stale")
    text = ac.label_markdown("x", read)
    assert "**Freshness:** warn" in text
    assert "- Warning (stale): no newer accepted generation within 36 hours" in text


# -- one empty-state message --------------------------------------------------------------
@pytest.mark.parametrize(
    "state",
    [
        "miss",
        "verified-empty",
        "unsupported",
        ac.NOT_CONFIGURED,
        ac.NO_HISTORICAL_SNAPSHOT,
        "unavailable",
    ],
)
def test_every_empty_state_has_one_message(state) -> None:
    assert ac.status_message(state)


@pytest.mark.parametrize("state", ["hit", "stale", "partial"])
def test_served_states_have_no_empty_state_message(state) -> None:
    assert ac.status_message(state) is None


def test_miss_read_carries_its_status_message(tmp_path) -> None:
    read = reader(tmp_path, []).read(AS_OF)
    rows = ac.label_rows([{"label": "Net worth", "value": None}], read)
    assert rows[0]["cache_state"] == "miss"
    assert rows[0]["state_message"] == ac.status_message("miss")
    assert ac.status_message("miss") in ac.label_markdown("x", read)


def test_ai_context_keys_are_unchanged(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    assert set(ac.ai_context(read)) == ac.AI_CONTEXT_KEYS

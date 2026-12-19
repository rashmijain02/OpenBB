"""``PORTFOLIO_WIDGETS_CANONICAL`` auto/on/legacy modes (#1729, follow-up of #1692).

Same contract as the advisor flag: unset or ``auto`` serves canonical whenever
any PDP setting is present (present but incomplete is a 503, never a legacy
fallback); ``on`` requires canonical; ``legacy`` is the documented fallback;
an unrecognised value fails closed (``on``), never a silent legacy answer.
Synthetic environments only; nothing reads a database.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import pytest
from openbb_portfolio import canonical

pm_canonical = pytest.importorskip("portfolio_utils.pm.canonical")
settings = pytest.importorskip("portfolio_utils.portfolio_db.read_api.settings")
advisor = pytest.importorskip("portfolio_utils.import_wizard.advisor_canonical")

ENV = canonical.ENABLE_ENV
HOST = "PDP_PORTFOLIO_DB_HOST"
OWNER = "PDP_READ_API_OWNER_ID"


def test_config_names_match_the_pdp_reader_settings():
    """The package cannot import portfolio_utils; the names are pinned here."""
    assert set(canonical.CONFIG_ENVS) == set(advisor.CONFIG_ENVS)
    assert OWNER == pm_canonical.OWNER_ENV
    assert settings.ENV_PREFIX == "PDP_PORTFOLIO_DB_"


@pytest.mark.parametrize("value", [None, "", "  ", "auto", "AUTO"])
def test_unset_is_auto_and_legacy_without_any_setting(value):
    env = {} if value is None else {ENV: value}
    assert canonical.mode(env) == "auto"
    assert canonical.enabled(env) is False


@pytest.mark.parametrize("name", [HOST, OWNER, "PDP_PORTFOLIO_DB_TLS_CA"])
def test_auto_with_any_pdp_setting_is_canonical(name):
    assert canonical.enabled({name: "x"}) is True
    assert canonical.enabled({ENV: "auto", name: "x"}) is True


def test_a_blank_setting_does_not_count_as_present():
    assert canonical.enabled({HOST: "  "}) is False


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "legacy", " Legacy "])
def test_legacy_modes_stay_legacy_even_when_configured(value):
    env = {ENV: value, HOST: "x", OWNER: "y"}
    assert canonical.mode(env) == "legacy"
    assert canonical.enabled(env) is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "ON"])
def test_on_modes_are_canonical_without_settings(value):
    assert canonical.mode({ENV: value}) == "on"
    assert canonical.enabled({ENV: value}) is True


@pytest.mark.parametrize("value", ["maybe", "2", "enabled", "of"])
def test_unrecognised_value_fails_closed_to_on(value):
    assert canonical.mode({ENV: value}) == "on"
    assert canonical.enabled({ENV: value}) is True


def test_auto_incomplete_settings_is_a_503_never_legacy():
    # present but incomplete: canonical is in force and the source refuses
    env = {HOST: "x"}
    assert canonical.enabled(env) is True
    with pytest.raises(canonical.CanonicalUnavailable):
        canonical.read(None, env)


def test_manifest_disables_retrieval_in_auto_with_settings(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv(HOST, "x")
    widgets = {w: {"name": w} for w in canonical.WIDGET_IDS}
    out = canonical.manifest_controls(widgets)
    assert all(out[w]["disableRetrievalForCopilot"] for w in canonical.WIDGET_IDS)


def test_manifest_untouched_in_legacy(monkeypatch):
    monkeypatch.setenv(ENV, "legacy")
    monkeypatch.setenv(HOST, "x")
    widgets = {w: {"name": w} for w in canonical.WIDGET_IDS}
    assert canonical.manifest_controls(widgets) == widgets

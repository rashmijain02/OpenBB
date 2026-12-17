"""Fidelity connection panel and erasure routes are deny-for-AI (#1566, #1580)."""

from __future__ import annotations

import pytest
from openbb_mcp_server.service.exposure_policy import ExposurePolicy

PANEL_OPERATIONS = (
    ("GET", "/advisor/connectors/{provider}/status"),
    ("GET", "/advisor/connectors/{provider}/accounts"),
    ("POST", "/connectors/{provider}/accounts/{account_ref}/decision"),
    ("GET", "/advisor/connectors/snaptrade/status"),
    ("POST", "/connectors/snaptrade/consent"),
    ("POST", "/connectors/snaptrade/sync-jobs"),
    ("POST", "/connectors/{provider}/erasure/preview"),
    ("POST", "/connectors/{provider}/erasure/confirm"),
    ("POST", "/connectors/snaptrade/erasure/preview"),
    ("POST", "/connectors/snaptrade/erasure/confirm"),
    ("POST", "/owner/session"),
    ("GET", "/owner/console"),
    ("GET", "/owner/console/console.js"),
    ("GET", "/owner/console/console.css"),
)
SCOPES = (
    "portfolio-venv-core-in-process",
    "live-intelligence-custom",
    "live-portfolio-custom",
)


@pytest.fixture(scope="module")
def policy() -> ExposurePolicy:
    """Return the committed policy (hash-checked against its catalog)."""
    return ExposurePolicy.load()


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize(("method", "path"), PANEL_OPERATIONS)
def test_panel_routes_are_restricted_for_every_profile(policy, scope, method, path):
    """The highest-priority matching rule is the panel deny rule, admitting none."""
    rules = [r for r in policy.document.rules if r.matches(scope, method, path)]
    assert rules, (scope, method, path)
    top = max(r.priority for r in rules)
    winners = [r for r in rules if r.priority == top]
    assert [r.id for r in winners] == ["deny-snaptrade-connector-panel"]
    rule = winners[0]
    assert rule.disposition == "restricted"
    assert not rule.admitted_profiles
    assert rule.reason


def test_panel_rule_has_an_accountable_family(policy) -> None:
    """The rule is owned by a work family naming #1566."""
    owners = policy.document.traceability.rule_owners
    family = policy.document.traceability.work_families[
        owners["deny-snaptrade-connector-panel"]
    ]
    assert any("#1566" in issue for issue in family.owner_issues)

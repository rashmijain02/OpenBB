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
    # owner controls page (#1694): covered by the /owner/ prefix
    ("GET", "/owner/controls"),
    ("GET", "/owner/controls/controls.js"),
    ("GET", "/owner/controls/controls.css"),
    ("GET", "/owner/controls/link"),
    ("POST", "/connectors/snaptrade/pause"),
    ("POST", "/connectors/snaptrade/resume"),
    ("POST", "/connectors/snaptrade/disconnect"),
    ("POST", "/connectors/snaptrade/reconnect"),
    ("POST", "/connectors/snaptrade/consent/revoke"),
    # API sync batch review (#1571)
    ("GET", "/advisor/connectors/{provider}/sync-batches"),
    ("POST", "/connectors/{provider}/sync-batches/{batch_id}/decision"),
    ("GET", "/advisor/connectors/snaptrade/sync-batches"),
    (
        "POST",
        "/connectors/snaptrade/sync-batches/batch_0123456789abcdef01234567/decision",
    ),
    # auto-publish policy versions (#1578)
    ("GET", "/advisor/connectors/{provider}/auto-publish-policies"),
    ("POST", "/connectors/{provider}/auto-publish-policies"),
    ("POST", "/connectors/{provider}/auto-publish-policies/revoke"),
    ("GET", "/advisor/connectors/snaptrade/auto-publish-policies"),
    ("POST", "/connectors/snaptrade/auto-publish-policies"),
    ("POST", "/connectors/snaptrade/auto-publish-policies/revoke"),
    # owner-approved pointer rollback (#1640)
    ("GET", "/owner/pointer-rollback"),
    ("POST", "/owner/pointer-rollback"),
    # owner-approved sweep classification (#1634)
    ("POST", "/owner/sweep-classification"),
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


def test_sync_batch_routes_are_named_in_the_rule(policy) -> None:
    """The #1571 routes are listed explicitly, not only through a prefix."""
    rule = next(
        r for r in policy.document.rules if r.id == "deny-snaptrade-connector-panel"
    )
    assert "/advisor/connectors/{provider}/sync-batches" in rule.paths
    assert "/connectors/{provider}/sync-batches/{batch_id}/decision" in rule.paths
    owners = policy.document.traceability.rule_owners
    family = policy.document.traceability.work_families[
        owners["deny-snaptrade-connector-panel"]
    ]
    assert any("#1571" in issue for issue in family.owner_issues)


def test_auto_publish_policy_routes_are_named_in_the_rule(policy) -> None:
    """The #1578 owner policy routes are listed explicitly (deny-for-AI)."""
    rule = next(
        r for r in policy.document.rules if r.id == "deny-snaptrade-connector-panel"
    )
    for path in (
        "/advisor/connectors/{provider}/auto-publish-policies",
        "/connectors/{provider}/auto-publish-policies",
        "/connectors/{provider}/auto-publish-policies/revoke",
    ):
        assert path in rule.paths
    owners = policy.document.traceability.rule_owners
    family = policy.document.traceability.work_families[
        owners["deny-snaptrade-connector-panel"]
    ]
    assert any("#1578" in issue for issue in family.owner_issues)


def test_pointer_rollback_route_is_named_in_the_rule(policy) -> None:
    """The #1640 owner rollback route is listed explicitly (deny-for-AI)."""
    rule = next(
        r for r in policy.document.rules if r.id == "deny-snaptrade-connector-panel"
    )
    assert "/owner/pointer-rollback" in rule.paths
    owners = policy.document.traceability.rule_owners
    family = policy.document.traceability.work_families[
        owners["deny-snaptrade-connector-panel"]
    ]
    assert any("#1640" in issue for issue in family.owner_issues)


def test_sweep_classification_route_is_named_in_the_rule(policy) -> None:
    """The #1634 owner sweep classification route is deny-for-AI, by name."""
    rule = next(
        r for r in policy.document.rules if r.id == "deny-snaptrade-connector-panel"
    )
    assert "/owner/sweep-classification" in rule.paths
    owners = policy.document.traceability.rule_owners
    family = policy.document.traceability.work_families[
        owners["deny-snaptrade-connector-panel"]
    ]
    assert any("#1634" in issue for issue in family.owner_issues)

"""Portfolio-based MCP capability and prompt drift contracts."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from openbb_mcp_server.service import coverage_diff
from openbb_mcp_server.service.capability_inventory import (
    InventoryDocument,
)
from openbb_mcp_server.service.coverage_diff import (
    AccessGrant,
    CoverageSnapshot,
    _family_evidence,
    _grant,
    _prompt_references,
    build_coverage_snapshot,
    compare_repository_coverage,
    compare_snapshots,
)
from openbb_mcp_server.service.exposure_policy import (
    ExposurePolicy,
    ReviewedWithdrawal,
)


def _snapshot(**changes) -> CoverageSnapshot:
    values = {
        "profile_name": "portfolio-read",
        "profile_alias_group": "portfolio",
        "api_prefix": "/api/v1",
        "profile_config_fingerprint": "f" * 64,
        "default_tool_categories": ("equity", "portfolio"),
        "enable_tool_discovery": True,
        "approved_capabilities": ("operation:GET:/api/v1/equity/price/quote",),
        "reviewed_policy_capabilities": ("operation:GET:/api/v1/equity/price/quote",),
        "routed_models": ("fmp_cached:EquityQuote",),
        "approved_tools": ("equity_price_quote",),
        "unknown_capabilities": (),
        "duplicate_names": (),
        "stale_prompt_references": (),
        "scope_limitations": (),
        "access_grants": {
            "operation:GET:/api/v1/equity/price/quote": AccessGrant(
                disposition="direct",
                access_class="provider_read",
                admitted_profiles=("platform-standard", "portfolio-read"),
                rule_id="core-provider-and-compute",
                family="fmp-routing-waves",
                evidence_digest="a" * 64,
                test_evidence_digest="a" * 64,
                implementation_evidence={"src/router.py": "a" * 64},
                test_evidence={"tests/test_router.py": "a" * 64},
                baseline_implementation_evidence={"src/router.py": "a" * 64},
                baseline_test_evidence={"tests/test_router.py": "a" * 64},
                evidence_complete=True,
                tests_verified=True,
            )
        },
    }
    values.update(changes)
    return CoverageSnapshot.model_validate(values)


def test_missing_approved_route_model_and_tool_are_blocking():
    """Approved base identities cannot disappear behind changed denominators."""
    report = compare_snapshots(
        _snapshot(),
        _snapshot(
            approved_capabilities=(),
            routed_models=(),
            approved_tools=(),
            access_grants={},
        ),
    )

    assert report.blocking
    assert report.lost_capabilities == ("operation:GET:/api/v1/equity/price/quote",)
    assert report.lost_models == ("fmp_cached:EquityQuote",)
    assert report.lost_tools == ("equity_price_quote",)


def test_unknown_duplicate_and_stale_prompt_reference_are_blocking():
    """Unowned additions and invalid prompt dependencies fail together."""
    report = compare_snapshots(
        _snapshot(),
        _snapshot(
            unknown_capabilities=("operation:GET:/api/v1/new/route",),
            duplicate_names=("tool_name:equity_price_quote",),
            stale_prompt_references=("deep_dive:missing_tool",),
        ),
    )

    assert report.blocking
    assert report.unknown_capabilities == ("operation:GET:/api/v1/new/route",)
    assert report.duplicate_names == ("tool_name:equity_price_quote",)
    assert report.stale_prompt_references == ("deep_dive:missing_tool",)


def test_repairing_an_already_stale_prompt_is_not_blocking():
    """A prompt unavailable in the base may change its missing references (#2300).

    Correcting a nonexistent tool name to a real tool that this profile does
    not install keeps the prompt unavailable; it is not a new regression.
    """
    report = compare_snapshots(
        _snapshot(stale_prompt_references=("deep_dive:missing tool: equity_news",)),
        _snapshot(stale_prompt_references=("deep_dive:missing tool: news_company",)),
    )

    assert report.stale_prompt_references == ()
    assert "stale_prompt_references" not in report.blocking_reasons


def test_a_working_prompt_that_becomes_stale_is_blocking():
    """Only prompts that were already stale in the base are exempt."""
    report = compare_snapshots(
        _snapshot(stale_prompt_references=("deep_dive:missing tool: a",)),
        _snapshot(
            stale_prompt_references=(
                "deep_dive:missing tool: b",
                "market_brief:missing tool: c",
            )
        ),
    )

    assert report.blocking
    assert report.stale_prompt_references == ("market_brief:missing tool: c",)


def test_prompt_addition_without_manifest_and_test_evidence_is_blocking():
    """Prompt names cannot bypass the evidence gate."""
    prompt_id = "prompt:new_prompt"
    base = _snapshot()
    report = compare_snapshots(
        base,
        _snapshot(
            approved_capabilities=tuple(
                sorted((*base.approved_capabilities, prompt_id))
            )
        ),
    )

    assert report.blocking
    assert report.unevidenced_additions == (prompt_id,)


def test_all_structured_prompt_dependency_kinds_are_validated():
    """Providers, packages, and resources fail alongside missing tools."""
    stale = _prompt_references(
        [
            {
                "name": "invalid_dependencies",
                "dependencies": {
                    "required_tools": ["missing_tool"],
                    "any_tool_groups": [],
                    "providers": ["missing_provider"],
                    "optional_packages": ["missing-package"],
                    "resources": ["resource://missing"],
                },
            }
        ],
        known_tools=set(),
        known_providers=set(),
        known_packages=set(),
        known_resources=set(),
    )

    assert stale == {
        "invalid_dependencies:missing tool: missing_tool",
        "invalid_dependencies:missing provider: missing_provider",
        "invalid_dependencies:missing optional package: missing-package",
        "invalid_dependencies:missing resource: resource://missing",
    }


def test_reviewed_addition_with_evidence_is_not_count_frozen():
    """Exact policy-owned additions pass without rewriting old denominators."""
    addition = "operation:GET:/api/v1/equity/price/new"
    grants = {
        **_snapshot().access_grants,
        addition: AccessGrant(
            disposition="direct",
            access_class="provider_read",
            admitted_profiles=("portfolio-read",),
            rule_id="core-provider-and-compute",
            family="fmp-routing-waves",
            evidence_digest="b" * 64,
            test_evidence_digest="b" * 64,
            implementation_evidence={"src/router.py": "b" * 64},
            test_evidence={"tests/test_router.py": "b" * 64},
            baseline_implementation_evidence={"src/router.py": "a" * 64},
            baseline_test_evidence={"tests/test_router.py": "a" * 64},
            evidence_complete=True,
            tests_verified=True,
        ),
    }
    report = compare_snapshots(
        _snapshot(),
        _snapshot(
            approved_capabilities=tuple(
                sorted(
                    (
                        "operation:GET:/api/v1/equity/price/quote",
                        addition,
                    )
                )
            ),
            approved_tools=tuple(sorted(("equity_price_quote", "equity_price_new"))),
            access_grants=grants,
        ),
    )

    assert not report.blocking
    assert report.reviewed_additions == (addition,)
    assert report.unevidenced_additions == ()


def test_previously_reviewed_policy_identity_can_bootstrap_enumeration():
    """Improved source discovery may reveal an already-reviewed capability."""
    capability_id = "specialist:agents:get_positions"
    base = _snapshot(
        approved_capabilities=(),
        approved_tools=(),
        reviewed_policy_capabilities=(capability_id,),
        scope_limitations=("agents-composed-routes:not-enumerated",),
    )
    head = _snapshot(
        approved_capabilities=(capability_id,),
        reviewed_policy_capabilities=(capability_id,),
    )

    report = compare_snapshots(base, head)

    assert not report.blocking
    assert report.reviewed_additions == (capability_id,)


def test_addition_in_existing_family_requires_updated_evidence():
    """A catalog entry alone is not evidence for a new implementation."""
    addition = "operation:GET:/api/v1/equity/price/new"
    grants = {
        **_snapshot().access_grants,
        addition: AccessGrant(
            disposition="direct",
            access_class="provider_read",
            admitted_profiles=("portfolio-read",),
            rule_id="core-provider-and-compute",
            family="fmp-routing-waves",
            evidence_digest="a" * 64,
            test_evidence_digest="a" * 64,
            implementation_evidence={"src/router.py": "a" * 64},
            test_evidence={"tests/test_router.py": "a" * 64},
            baseline_implementation_evidence={"src/router.py": "a" * 64},
            baseline_test_evidence={"tests/test_router.py": "a" * 64},
            evidence_complete=True,
            tests_verified=True,
        ),
    }
    report = compare_snapshots(
        _snapshot(),
        _snapshot(
            approved_capabilities=tuple(
                sorted(
                    (
                        "operation:GET:/api/v1/equity/price/quote",
                        addition,
                    )
                )
            ),
            access_grants=grants,
        ),
    )

    assert report.blocking
    assert report.unevidenced_additions == (addition,)


@pytest.mark.parametrize(
    "evidence_update",
    [
        {
            "evidence_digest": "b" * 64,
            "implementation_evidence": {"src/router.py": "b" * 64},
        },
        {
            "test_evidence_digest": "b" * 64,
            "test_evidence": {"tests/test_router.py": "b" * 64},
        },
        {
            "evidence_digest": "b" * 64,
            "test_evidence_digest": "b" * 64,
            "implementation_evidence": {"src/unrelated.py": "b" * 64},
            "test_evidence": {"tests/test_unrelated.py": "b" * 64},
            "baseline_implementation_evidence": {},
            "baseline_test_evidence": {},
        },
    ],
)
def test_one_sided_or_remapped_evidence_cannot_approve_addition(
    evidence_update,
):
    """Both corresponding implementation and test contents must change."""
    addition = "operation:GET:/api/v1/equity/price/new"
    base = _snapshot()
    grant = base.access_grants["operation:GET:/api/v1/equity/price/quote"].model_copy(
        update={
            "admitted_profiles": ("portfolio-read",),
            **evidence_update,
        }
    )
    report = compare_snapshots(
        base,
        _snapshot(
            approved_capabilities=tuple(
                sorted((*base.approved_capabilities, addition))
            ),
            access_grants={
                **base.access_grants,
                addition: grant,
            },
        ),
    )

    assert report.blocking
    assert report.unevidenced_additions == (addition,)


def test_widened_access_requires_changed_complete_evidence():
    """A policy edit alone cannot silently broaden an existing operation."""
    widened = AccessGrant(
        disposition="direct",
        access_class="provider_read",
        admitted_profiles=(
            "platform-standard",
            "portfolio-read",
            "portfolio-ops",
        ),
        rule_id="core-provider-and-compute",
        family="fmp-routing-waves",
        evidence_digest="a" * 64,
        test_evidence_digest="a" * 64,
        implementation_evidence={"src/router.py": "a" * 64},
        test_evidence={"tests/test_router.py": "a" * 64},
        baseline_implementation_evidence={"src/router.py": "a" * 64},
        baseline_test_evidence={"tests/test_router.py": "a" * 64},
        evidence_complete=True,
        tests_verified=True,
    )
    unsupported = compare_snapshots(
        _snapshot(),
        _snapshot(access_grants={"operation:GET:/api/v1/equity/price/quote": widened}),
    )
    assert unsupported.blocking
    assert unsupported.unreviewed_widening == (
        "operation:GET:/api/v1/equity/price/quote",
    )

    reviewed = compare_snapshots(
        _snapshot(),
        _snapshot(
            access_grants={
                "operation:GET:/api/v1/equity/price/quote": widened.model_copy(
                    update={
                        "evidence_digest": "c" * 64,
                        "test_evidence_digest": "c" * 64,
                        "implementation_evidence": {"src/router.py": "c" * 64},
                        "test_evidence": {"tests/test_router.py": "c" * 64},
                    }
                )
            }
        ),
    )
    assert not reviewed.blocking
    assert reviewed.unreviewed_widening == ()


@pytest.mark.parametrize(
    ("base_changes", "head_changes"),
    [
        (
            {"disposition": "workspace_indirect"},
            {"disposition": "direct"},
        ),
        (
            {"access_class": "provider_read"},
            {"access_class": "financial_mutation"},
        ),
        (
            {"access_class": "provider_read"},
            {"access_class": "private_portfolio_read"},
        ),
    ],
)
def test_directness_and_mutation_transitions_are_widening(
    base_changes,
    head_changes,
):
    """Direct exposure and mutation classes require changed evidence."""
    capability_id = "operation:GET:/api/v1/equity/price/quote"
    original = _snapshot().access_grants[capability_id]
    base = _snapshot(
        access_grants={capability_id: original.model_copy(update=base_changes)}
    )
    head = _snapshot(
        access_grants={capability_id: original.model_copy(update=head_changes)}
    )

    report = compare_snapshots(base, head)

    assert report.blocking
    assert report.unreviewed_widening == (capability_id,)


def test_replacing_one_admitted_profile_is_widening():
    """A newly admitted profile cannot hide behind a simultaneous removal."""
    capability_id = "operation:GET:/api/v1/equity/price/quote"
    base = _snapshot()
    original = base.access_grants[capability_id]
    head = _snapshot(
        access_grants={
            capability_id: original.model_copy(
                update={
                    "admitted_profiles": (
                        "platform-standard",
                        "portfolio-ops",
                    )
                }
            )
        }
    )

    report = compare_snapshots(base, head)

    assert report.blocking
    assert report.unreviewed_widening == (capability_id,)


def test_policy_prose_cannot_change_source_evidence_digest():
    """Self-authored rationale edits are not implementation evidence."""
    repo_root = Path(__file__).resolve().parents[5]
    policy = ExposurePolicy.load()
    family_name = "fmp-routing-waves"
    family = policy.document.traceability.work_families[family_name]
    changed_family = family.model_copy(
        update={"rationale": "Different policy prose without source changes."}
    )
    changed_families = {
        **policy.document.traceability.work_families,
        family_name: changed_family,
    }
    changed_traceability = policy.document.traceability.model_copy(
        update={"work_families": changed_families}
    )
    changed_policy = ExposurePolicy(
        policy.document.model_copy(update={"traceability": changed_traceability}),
        policy.reviewed_operations,
    )

    original = _family_evidence(
        policy,
        "core-provider-and-compute",
        repo_root,
        repo_root,
        policy,
    )
    changed = _family_evidence(
        changed_policy,
        "core-provider-and-compute",
        repo_root,
        repo_root,
        policy,
    )

    assert original == changed


def test_profile_configuration_must_remain_compatible():
    """Base/head inventories cannot compare unrelated profile aliases."""
    report = compare_snapshots(
        _snapshot(),
        _snapshot(profile_config_fingerprint="e" * 64),
    )

    assert report.blocking
    assert report.profile_mismatch == (
        f"profile_config_fingerprint:{'f' * 64}!={'e' * 64}",
    )


def test_current_repository_inventory_and_prompts_have_no_self_drift(
    tmp_path, monkeypatch
):
    """The real Portfolio inventory, policy, and prompt manifest reconcile."""
    repo_root = Path(__file__).resolve().parents[5]
    output_dir = tmp_path / "portfolio-read"
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(repo_root / "scripts" / "audit_mcp_capabilities.py"),
            "--profile",
            "portfolio-read",
            "--output-dir",
            str(output_dir),
            "--metadata-only",
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    document = InventoryDocument.model_validate_json(
        (output_dir / "inventory.json").read_text(encoding="utf-8")
    )

    report = compare_repository_coverage(
        document,
        document,
        base_repository=repo_root,
        head_repository=repo_root,
    )

    assert not report.blocking, json.dumps(report.model_dump(mode="json"), indent=2)
    assert report.lost_capabilities == ()
    assert report.stale_prompt_references == ()

    # The snapshot carries the policy's explicit withdrawal list (#1707).
    declared_id = "operation:live-intelligence-custom:GET:/pi/equity/header"
    original_assets = coverage_diff._policy_assets

    def _with_declaration(repository):
        policy, assets = original_assets(repository)
        traceability = policy.document.traceability.model_copy(
            update={
                "reviewed_withdrawals": {
                    declared_id: ReviewedWithdrawal(
                        owner_issues=("#1707",), rationale="Synthetic."
                    )
                }
            }
        )
        return (
            ExposurePolicy(
                policy.document.model_copy(update={"traceability": traceability}),
                policy.reviewed_operations,
            ),
            assets,
        )

    monkeypatch.setattr(coverage_diff, "_policy_assets", _with_declaration)
    snapshot = build_coverage_snapshot(document, repository=repo_root)
    assert snapshot.declared_withdrawals == (declared_id,)

    policy = ExposurePolicy.load()
    candidate = None
    for record in document.capabilities.records:
        if not record.operation or not record.tool_name:
            continue
        try:
            decision = policy.classify_path(
                record.operation.method,
                record.operation.path,
            )
        except (KeyError, ValueError):
            continue
        if decision.disposition in {
            "direct",
            "workspace_indirect",
            "metadata_only",
        }:
            candidate = (record.operation, decision.capability_id)
            break
    assert candidate is not None
    operation, capability_id = candidate
    retained_records = tuple(
        record
        for record in document.capabilities.records
        if not (
            record.operation
            and record.operation.method == operation.method
            and record.operation.path == operation.path
        )
    )
    missing_route = document.model_copy(
        update={
            "capabilities": document.capabilities.model_copy(
                update={"records": retained_records}
            )
        }
    )
    missing_report = compare_repository_coverage(
        document,
        missing_route,
        base_repository=repo_root,
        head_repository=repo_root,
    )
    assert missing_report.blocking
    assert capability_id in missing_report.lost_capabilities


def test_ops_inventory_source_enumerates_jobs_and_specialists(tmp_path):
    """Operator and separate stdio surfaces cannot exist only in policy prose."""
    repo_root = Path(__file__).resolve().parents[5]
    output_dir = tmp_path / "portfolio-ops"
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(repo_root / "scripts" / "audit_mcp_capabilities.py"),
            "--profile",
            "portfolio-ops",
            "--output-dir",
            str(output_dir),
            "--metadata-only",
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    document = InventoryDocument.model_validate_json(
        (output_dir / "inventory.json").read_text(encoding="utf-8")
    )
    route_paths = {
        record.operation.path
        for record in document.capabilities.records
        if record.operation
    }
    specialist_tools = {
        surface: {
            item.tool_name
            for item in document.capabilities.records
            if item.surface == surface and item.tool_name
        }
        for surface in ("agents", "daytrade")
    }

    assert {
        "/api/v1/cache/jobs/definitions",
        "/api/v1/cache/jobs/health",
        "/api/v1/cache/jobs/runs/{run_id}",
        "/api/v1/cache/jobs/portfolio.position_history/trigger",
        "/api/v1/cache/jobs/portfolio.etf_holdings/trigger",
        "/tt/scan/trigger",
    } <= route_paths
    assert specialist_tools == {
        "agents": {"get_positions", "get_sector_exposure"},
        "daytrade": {
            "quote_batch",
            "market_movers",
            "company_news",
            "session_status",
            "journal_summary",
            "fills_for_session",
        },
    }


def _policy_with_new_family(source_evidence: tuple[str, ...]) -> ExposurePolicy:
    policy = ExposurePolicy.load()
    template = policy.document.traceability.work_families["fmp-routing-waves"]
    family = template.model_copy(
        update={
            "owner_issues": ("#0 Synthetic new family",),
            "source_evidence": source_evidence,
        }
    )
    traceability = policy.document.traceability.model_copy(
        update={
            "work_families": {
                **policy.document.traceability.work_families,
                "synthetic-new-family": family,
            },
            "rule_owners": {
                **policy.document.traceability.rule_owners,
                "synthetic-new-rule": "synthetic-new-family",
            },
        }
    )
    return ExposurePolicy(
        policy.document.model_copy(update={"traceability": traceability}),
        policy.reviewed_operations,
    )


def _new_family_grant(head_root: Path, base_root: Path, sources) -> AccessGrant:
    head_policy = _policy_with_new_family(sources)
    (
        family,
        evidence_digest,
        test_digest,
        implementation,
        tests,
        baseline_implementation,
        baseline_tests,
        complete,
    ) = _family_evidence(
        head_policy, "synthetic-new-rule", head_root, base_root, ExposurePolicy.load()
    )
    return AccessGrant(
        disposition="direct",
        access_class="story_state",
        admitted_profiles=("portfolio-read",),
        rule_id="synthetic-new-rule",
        family=family,
        evidence_digest=evidence_digest,
        test_evidence_digest=test_digest,
        implementation_evidence=implementation,
        test_evidence=tests,
        baseline_implementation_evidence=baseline_implementation,
        baseline_test_evidence=baseline_tests,
        evidence_complete=complete,
        tests_verified=True,
    )


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_new_family_with_newly_added_files_is_changed_evidence(tmp_path):
    """A brand-new family's new implementation and tests count as changed (#2216)."""
    from openbb_mcp_server.service.coverage_diff import (  # pylint: disable=import-outside-toplevel
        _mapped_content_changed,
    )

    head, base = tmp_path / "head", tmp_path / "base"
    base.mkdir()
    _write(head, "pkg/new_adapter.py", "ROUTES = 1\n")
    _write(head, "pkg/tests/test_new_adapter.py", "def test_routes(): pass\n")
    grant = _new_family_grant(
        head, base, ("pkg/new_adapter.py", "pkg/tests/test_new_adapter.py")
    )
    assert grant.evidence_complete
    assert _mapped_content_changed(grant)


def test_new_family_over_unchanged_existing_files_is_not_changed(tmp_path):
    """Pointing a new family at untouched files is not new evidence."""
    from openbb_mcp_server.service.coverage_diff import (  # pylint: disable=import-outside-toplevel
        _mapped_content_changed,
    )

    head, base = tmp_path / "head", tmp_path / "base"
    for root in (head, base):
        _write(root, "pkg/old_adapter.py", "ROUTES = 1\n")
        _write(root, "pkg/tests/test_old_adapter.py", "def test_routes(): pass\n")
    grant = _new_family_grant(
        head, base, ("pkg/old_adapter.py", "pkg/tests/test_old_adapter.py")
    )
    assert grant.evidence_complete
    assert not _mapped_content_changed(grant)


_QUOTE = "operation:GET:/api/v1/equity/price/quote"


def _denied_grant(**changes) -> AccessGrant:
    """Head grant that denies the quote to every profile (#1689)."""
    values = {
        "disposition": "restricted",
        "access_class": "private_portfolio_read",
        "admitted_profiles": (),
        "rule_id": "deny-fidelity-derived-default",
        "family": "fidelity-private-withheld",
        "test_evidence": {"tests/test_withheld.py": "c" * 64},
        "baseline_test_evidence": {"tests/test_withheld.py": "0" * 64},
    }
    values.update(changes)
    return _snapshot().access_grants[_QUOTE].model_copy(update=values)


def _withdrawn_head(
    grant: AccessGrant, declared: tuple[str, ...] = (_QUOTE,)
) -> CoverageSnapshot:
    return _snapshot(
        approved_capabilities=(),
        reviewed_policy_capabilities=(),
        approved_tools=(),
        access_grants={_QUOTE: grant},
        declared_withdrawals=declared,
    )


def test_explicitly_denied_capability_is_a_reviewed_withdrawal():
    """A policy deny with changed regression evidence withdraws its tool too."""
    base = _snapshot(tool_capabilities={"equity_price_quote": (_QUOTE,)})

    report = compare_snapshots(base, _withdrawn_head(_denied_grant()))

    assert not report.blocking
    assert report.reviewed_withdrawals == (_QUOTE,)
    assert report.lost_capabilities == ()
    assert report.lost_tools == ()
    assert report.unreviewed_widening == ()


@pytest.mark.parametrize(
    "changes",
    [
        {"tests_verified": False},
        {"evidence_complete": False},
        {"baseline_test_evidence": {"tests/test_withheld.py": "c" * 64}},
        {"admitted_profiles": ("portfolio-ops",)},
        {"disposition": "metadata_only"},
    ],
)
def test_withdrawal_without_reviewed_deny_stays_blocking(changes):
    """Unverified, unchanged-test or still-admitted removals keep blocking."""
    base = _snapshot(tool_capabilities={"equity_price_quote": (_QUOTE,)})

    report = compare_snapshots(base, _withdrawn_head(_denied_grant(**changes)))

    assert report.blocking
    assert report.reviewed_withdrawals == ()
    assert report.lost_capabilities == (_QUOTE,)
    assert report.lost_tools == ("equity_price_quote",)


def test_lost_tool_without_traced_capability_stays_blocking():
    """A tool not traced to withdrawn capabilities cannot vanish silently."""
    report = compare_snapshots(_snapshot(), _withdrawn_head(_denied_grant()))

    assert report.reviewed_withdrawals == (_QUOTE,)
    assert report.blocking
    assert report.lost_tools == ("equity_price_quote",)


def test_withdrawal_needs_an_explicit_per_capability_declaration():
    """A changed family test alone does not approve a withdrawal (#1707)."""
    base = _snapshot(tool_capabilities={"equity_price_quote": (_QUOTE,)})

    report = compare_snapshots(base, _withdrawn_head(_denied_grant(), declared=()))

    assert report.blocking
    assert report.reviewed_withdrawals == ()
    assert report.lost_capabilities == (_QUOTE,)
    assert report.lost_tools == ("equity_price_quote",)


def _lowered_public_symbol_policy(declare: bool) -> ExposurePolicy:
    """Real policy with public-symbol-market-reads below the #1689 deny rule."""
    policy = ExposurePolicy.load()
    deny = next(
        rule
        for rule in policy.document.rules
        if rule.id == "deny-fidelity-derived-default"
    )
    rules = tuple(
        (
            rule.model_copy(update={"priority": deny.priority - 1})
            if rule.id == "public-symbol-market-reads"
            else rule
        )
        for rule in policy.document.rules
    )
    traceability = policy.document.traceability
    if declare:
        withdrawn = {
            decision.capability_id: ReviewedWithdrawal(
                owner_issues=("#1707 synthetic",), rationale="Synthetic."
            )
            for decision in _public_symbol_decisions(policy)
        }
        traceability = traceability.model_copy(
            update={"reviewed_withdrawals": withdrawn}
        )
    return ExposurePolicy(
        policy.document.model_copy(
            update={"rules": rules, "traceability": traceability}
        ),
        policy.reviewed_operations,
    )


def _public_symbol_decisions(policy: ExposurePolicy) -> list:
    return [
        decision
        for scope, method, path in sorted(policy.reviewed_operations)
        if (decision := policy.classify_operation(scope, method, path)).rule_id
        == "public-symbol-market-reads"
    ]


def _scenario_report(tmp_path: Path, *, declare: bool):
    """Base/head reports for the #1707 scenario over real policy and files.

    The head lowers ``public-symbol-market-reads`` below
    ``deny-fidelity-derived-default`` and only touches a comment in the
    #1689 contract test (a file mapped to the deny rule's family).
    """
    repo_root = Path(__file__).resolve().parents[5]
    base_policy = ExposurePolicy.load()
    head_policy = _lowered_public_symbol_policy(declare)
    family = head_policy.document.traceability.work_families[
        "fidelity-private-withheld"
    ]
    head_root = tmp_path / "head"
    for source in family.source_evidence:
        text = (repo_root / source).read_text(encoding="utf-8")
        if source.endswith("test_fidelity_private_withheld_1689.py"):
            text += "\n# comment-only touch\n"
        _write(head_root, source, text)

    decisions = _public_symbol_decisions(base_policy)
    assert len(decisions) >= 25
    base_grants, head_grants = {}, {}
    for decision in decisions:
        base_grants[decision.capability_id] = _grant(
            base_policy,
            decision,
            repo_root,
            tests_verified=True,
            baseline_repository=repo_root,
            baseline_policy=base_policy,
        )
        head_decision = head_policy.classify_operation(
            *decision.capability_id.removeprefix("operation:").split(":", 2)
        )
        assert head_decision.rule_id == "deny-fidelity-derived-default"
        head_grants[decision.capability_id] = _grant(
            head_policy,
            head_decision,
            head_root,
            tests_verified=True,
            baseline_repository=repo_root,
            baseline_policy=base_policy,
        )
    capabilities = tuple(sorted(base_grants))
    tools = {
        f"intelligence_tool_{index}": (cid,) for index, cid in enumerate(capabilities)
    }
    base = _snapshot(
        approved_capabilities=capabilities,
        reviewed_policy_capabilities=capabilities,
        approved_tools=tuple(sorted(tools)),
        access_grants=base_grants,
        tool_capabilities=tools,
    )
    head = _snapshot(
        approved_capabilities=(),
        reviewed_policy_capabilities=(),
        approved_tools=(),
        access_grants=head_grants,
        declared_withdrawals=tuple(
            sorted(head_policy.document.traceability.reviewed_withdrawals)
        ),
    )
    return compare_snapshots(base, head), capabilities, tuple(sorted(tools))


def test_lowering_public_symbol_rule_with_a_comment_touch_blocks(tmp_path):
    """#1707 scenario: ~25 /pi/equity reads cannot vanish behind a comment edit."""
    report, capabilities, tools = _scenario_report(tmp_path, declare=False)

    assert report.blocking
    assert report.reviewed_withdrawals == ()
    assert report.lost_capabilities == capabilities
    assert report.lost_tools == tools


def test_declared_per_capability_withdrawal_of_the_same_change_passes(tmp_path):
    """The same change passes once each capability is declared (positive control)."""
    report, capabilities, _tools = _scenario_report(tmp_path, declare=True)

    assert not report.blocking, report.blocking_reasons
    assert report.reviewed_withdrawals == capabilities


@pytest.mark.parametrize(
    "entry",
    [
        {"owner_issues": [], "rationale": "x"},
        {"owner_issues": ["#1707"], "rationale": ""},
    ],
)
def test_reviewed_withdrawal_requires_owner_and_rationale(entry):
    """A declaration without an owning issue or rationale is rejected."""
    with pytest.raises(ValueError):
        ReviewedWithdrawal.model_validate(entry)


def test_reviewed_withdrawal_keys_must_be_capability_ids():
    """A declaration must name an exact capability, not a path prefix."""
    policy = ExposurePolicy.load()
    entry = ReviewedWithdrawal(owner_issues=("#1707",), rationale="x")
    with pytest.raises(ValueError):
        policy.document.traceability.model_validate(
            {
                **policy.document.traceability.model_dump(),
                "reviewed_withdrawals": {"/pi/equity/": entry.model_dump()},
            }
        )


def test_denying_a_capability_to_every_profile_is_not_widening():
    """A higher sensitivity label on a fully denied grant is a narrowing."""
    head = _snapshot(access_grants={_QUOTE: _denied_grant()})

    report = compare_snapshots(_snapshot(), head)

    assert report.unreviewed_widening == ()

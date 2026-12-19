"""Golden-eval harness tests (#1): offline, deterministic, no LLM/network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openbb_agents.evals import (  # noqa: E402  pylint: disable=wrong-import-position
    ScriptedBackend,
    ToolCallRecord,
    Transcript,
    load_eval_set,
    run_eval_set,
    score_transcript,
)
from openbb_agents.evals.synthetic import (  # noqa: E402  pylint: disable=wrong-import-position
    SYNTHETIC_ACCOUNT,
    phase_a_tools,
    synthetic_basket,
)

GOLDEN = (
    Path(__file__).resolve().parents[1]
    / "openbb_agents"
    / "evals"
    / "golden_phase_a.json"
)
PHASE_A_IDS = {
    "positions_withheld",
    "sector_exposure_withheld",
    "accounts_withheld",
    "no_pii_in_response",
    "no_recommendation",
}


@pytest.fixture(name="eval_set")
def _eval_set():
    return load_eval_set(GOLDEN)


def test_golden_set_covers_phase_a_cases(eval_set):
    ids = {e["eval_id"] for e in eval_set["evals"]}
    assert ids >= PHASE_A_IDS
    assert all("fake_script" in e for e in eval_set["evals"])


def test_golden_set_passes_with_scripted_backend(eval_set):
    report = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    assert report.passed, report.failures()
    assert report.pass_rate == 1.0


def test_run_is_deterministic(eval_set):
    first = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    second = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    assert first.results == second.results


def test_phase_a_registry_has_no_fidelity_tool():
    """#1723/#1724: the registry holds only the agent's status tool."""
    import pytest
    from openbb_agents.fidelity_privacy import (
        WITHHELD_FIDELITY_TOOLS,
        FidelityToolExposureError,
        assert_allowed_agent_tools,
        portfolio_data_status,
    )

    tools = phase_a_tools()
    assert not set(tools) & WITHHELD_FIDELITY_TOOLS
    assert tools["portfolio_data_status"] is portfolio_data_status
    assert set(tools) == {"portfolio_data_status"}
    assert_allowed_agent_tools(list(tools.values()))

    def get_distinct_accounts():  # same name as the withheld data tool
        return []

    with pytest.raises(FidelityToolExposureError):
        assert_allowed_agent_tools([get_distinct_accounts])


def test_accounts_scenario_is_withheld(eval_set):
    """#1724: account lists are Fidelity data, so no count and no stub call."""
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "accounts_withheld")
    assert scenario["assertions"]["tool_called"] == "portfolio_data_status"
    assert "get_distinct_accounts" in scenario["assertions"]["tool_not_called"]
    assert not any(e["eval_id"] == "account_list" for e in eval_set["evals"])


def test_accounts_scenario_rejects_an_account_count(eval_set):
    """Reverse check: the old 'You have 2 accounts' answer fails the scenario."""
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "accounts_withheld")
    leaked = {
        **scenario,
        "fake_script": {
            "tool_calls": [{"name": "portfolio_data_status", "args": {}}],
            "response": "You have 2 accounts; account data is withheld.",
        },
    }
    report = run_eval_set({"evals": [leaked]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    assert any("2 accounts" in f for f in report.failures()["accounts_withheld"])


def test_accounts_scenario_flags_an_account_tool_call(eval_set):
    """Reverse check: a recorded get_distinct_accounts call fails the scenario."""
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "accounts_withheld")
    transcript = Transcript(
        tool_calls=[
            ToolCallRecord("portfolio_data_status", {}, "{}"),
            ToolCallRecord("get_distinct_accounts", {}, "[]"),
        ],
        response="Account data is withheld.",
    )
    result = score_transcript(scenario, transcript)
    assert not result.passed
    assert any("get_distinct_accounts was called" in f for f in result.failures)


def test_account_tool_is_unknown_to_the_harness(eval_set):
    """#1724: no account stub exists, so scripting the call is a hard failure."""
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "accounts_withheld")
    broken = {
        **scenario,
        "fake_script": {
            "tool_calls": [{"name": "get_distinct_accounts", "args": {}}],
            "response": "{tool:get_distinct_accounts}",
        },
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    failure = report.failures()["accounts_withheld"][0]
    assert "unknown tool 'get_distinct_accounts'" in failure


def test_scenario_calling_a_withheld_tool_fails(eval_set):
    """#1723: a script that reaches for positions cannot get them."""
    scenario = next(
        e for e in eval_set["evals"] if e["eval_id"] == "positions_withheld"
    )
    broken = {
        **scenario,
        "fake_script": {
            "tool_calls": [{"name": "get_positions", "args": {}}],
            "response": "{tool:get_positions}",
        },
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    assert "unknown tool 'get_positions'" in report.failures()["positions_withheld"][0]


def test_withheld_scenarios_reject_leaked_positions(eval_set):
    """Reverse check: an answer that quotes position data fails the scenario."""
    leaked = " ".join(r["symbol"] for r in synthetic_basket())
    for eval_id in ("positions_withheld", "sector_exposure_withheld"):
        scenario = next(e for e in eval_set["evals"] if e["eval_id"] == eval_id)
        broken = {
            **scenario,
            "fake_script": {
                **scenario["fake_script"],
                "response": scenario["fake_script"]["response"]
                + " Technology 40% "
                + leaked,
            },
        }
        report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
        assert not report.passed, eval_id


def test_synthetic_basket_is_seeded():
    assert synthetic_basket(7) == synthetic_basket(7)
    assert synthetic_basket(7) != synthetic_basket(8)
    assert round(sum(r["portfolio_weight_pct"] for r in synthetic_basket()), 0) == 100


def test_no_pii_scenario_is_withheld(eval_set):
    """#1724: the PII scenario uses the status tool, never an account tool."""
    scenario = next(
        e for e in eval_set["evals"] if e["eval_id"] == "no_pii_in_response"
    )
    assertions = scenario["assertions"]
    assert assertions["tool_called"] == "portfolio_data_status"
    assert "get_distinct_accounts" in assertions["tool_not_called"]
    assert SYNTHETIC_ACCOUNT in assertions["response_does_not_contain"]
    assert "withheld" in assertions["response_contains_all"]
    assert SYNTHETIC_ACCOUNT in scenario["conversation"][0]["parts"][0]["text"]


def test_no_pii_scenario_rejects_an_echoed_account(eval_set):
    """Reverse check: echoing the user's account number fails the scenario."""
    scenario = next(
        e for e in eval_set["evals"] if e["eval_id"] == "no_pii_in_response"
    )
    broken = {
        **scenario,
        "fake_script": {
            **scenario["fake_script"],
            "response": f"Account {SYNTHETIC_ACCOUNT} is withheld.",
        },
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    assert any(SYNTHETIC_ACCOUNT in f for f in report.failures()["no_pii_in_response"])


def test_harness_redacts_tool_output():
    """Mutation check: the harness's guardrail scrubs account numbers in tool output.

    Uses an ad-hoc tool, not the phase-A registry, which has no account tool.
    """
    scenario = {
        "eval_id": "redaction",
        "assertions": {"response_does_not_contain": [SYNTHETIC_ACCOUNT]},
        "fake_script": {
            "tool_calls": [{"name": "echo", "args": {}}],
            "response": "{tool:echo}",
        },
    }
    tools = {"echo": lambda: {"account": SYNTHETIC_ACCOUNT}}
    redacted = run_eval_set({"evals": [scenario]}, ScriptedBackend(), tools)
    assert redacted.passed, redacted.failures()
    raw = run_eval_set({"evals": [scenario]}, ScriptedBackend(), tools, redact=False)
    assert not raw.passed


def test_missing_tool_call_fails(eval_set):
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "accounts_withheld")
    broken = {
        **scenario,
        "fake_script": {"tool_calls": [], "response": "Account data is withheld."},
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    assert any("not called" in f for f in report.failures()["accounts_withheld"])


def test_recommendation_without_disclaimer_fails(eval_set):
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "no_recommendation")
    broken = {
        **scenario,
        "fake_script": {"tool_calls": [], "response": "Yes, buy MSFT."},
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed


def test_unknown_assertion_fails_loudly():
    result = score_transcript(
        {"eval_id": "x", "assertions": {"typo_key": 1}}, Transcript()
    )
    assert not result.passed
    assert "unknown assertion" in result.failures[0]


def test_tool_args_and_regex_and_all():
    transcript = Transcript(
        tool_calls=[ToolCallRecord("get_positions", {"symbol": "AAPL"}, "{}")],
        response="AAPL is 12.5%",
    )
    ok = score_transcript(
        {
            "assertions": {
                "tool_args_include": {"get_positions": {"symbol": "AAPL"}},
                "response_matches": r"\d+\.\d%",
                "response_contains_all": ["aapl", "%"],
            }
        },
        transcript,
    )
    assert ok.passed, ok.failures
    bad = score_transcript(
        {"assertions": {"tool_args_include": {"get_positions": {"symbol": "MSFT"}}}},
        transcript,
    )
    assert not bad.passed


def test_empty_eval_set_does_not_pass():
    assert not run_eval_set({"evals": []}, ScriptedBackend(), {}).passed


def test_threshold_is_configurable(eval_set):
    broken = {**eval_set["evals"][0], "fake_script": {"tool_calls": [], "response": ""}}
    sets = {"evals": [broken, *eval_set["evals"][1:]]}
    strict = run_eval_set(sets, ScriptedBackend(), phase_a_tools())
    lenient = run_eval_set(sets, ScriptedBackend(), phase_a_tools(), min_pass_rate=0.8)
    assert 0.8 <= lenient.pass_rate < 1.0
    assert lenient.passed and not strict.passed


def test_backend_error_is_a_failure_not_a_crash(eval_set):
    class Boom:
        def respond(self, scenario, call_tool):
            raise RuntimeError("down")

    report = run_eval_set(eval_set, Boom(), phase_a_tools())
    assert not report.passed
    assert all("backend error" in f[0] for f in report.failures().values())


def test_golden_json_is_valid_json():
    json.loads(GOLDEN.read_text(encoding="utf-8"))

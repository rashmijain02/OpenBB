"""Context & Trust Bar and header households from the real backends (#1535).

Synthetic fixtures only: every backend answer is faked through the
``settings_status.HTTP_GET`` seam (conftest makes it offline by default).
"""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest
from advisor_demo import (
    app as app_module,
    apps,
    settings_status,
    trust,
    widgets,
)
from fastapi.testclient import TestClient

IW = "http://iw.test:6140"
PI = "http://pi.test:6120"
LLM = "http://llm.test:14000"
IW_TOKEN = "synthetic-iw-token"  # noqa: S105  # nosec B105
PI_TOKEN = "synthetic-pi-token"  # noqa: S105  # nosec B105
DEMO_TOKEN = "synthetic-demo-token"  # noqa: S105  # nosec B105

# AC-01 coverage markdown (format of advisor_accounts.coverage_markdown).
COVERAGE_MD = (
    "**As of 2026-11-30** (valuation date)  \n"
    "Included in net worth: 9 accounts  \n"
    "Excluded by the register: 1 (Old Card 4111-1111-1111-1234)  \n"
    "Stale: 1 (Joint Brokerage (40 days))  \n"
    "Unknown (no data on file): 2 (HSA, Roth IRA)  \n"
    "_Unknown is not zero: accounts without data are not counted as $0._"
)
FRESHNESS_ROWS = [
    {"family": "Quotes", "fresh_pct": 99.0, "sla_hours": 1, "state": "fresh"},
    {"family": "Prices", "fresh_pct": 98.0, "sla_hours": 24, "state": "fresh"},
    {"family": "Profiles", "fresh_pct": 97.0, "sla_hours": 168, "state": "fresh"},
    {"family": "Filings", "fresh_pct": 40.0, "sla_hours": 24, "state": "stale"},
    {"family": "Ratings", "fresh_pct": 0.0, "sla_hours": 24, "state": "plan-limited"},
]
KPIS = [
    {"label": "Inbox", "value": 1},
    {"label": "Needs review", "value": 2},
    {"label": "Possible duplicates", "value": 0},
    {"label": "Quarantined", "value": 0},
    {"label": "Corrections", "value": 1},
    {"label": "Accepted (2026)", "value": 5},
]
HOUSEHOLDS = [
    {"label": "jain-household", "value": "jain-household"},
    {"label": "Account (****1234)", "value": "fam-4111-1111-1234"},
]


class FakeStack:
    """Synthetic backends keyed by path; records every call."""

    def __init__(self, **overrides):
        self.answers = {
            IW + "/advisor/accounts/coverage": (200, COVERAGE_MD),
            IW + "/w/kpis": (200, KPIS),
            IW + "/options/households": (200, HOUSEHOLDS),
            PI + "/pi/ops/freshness": (200, FRESHNESS_ROWS),
            LLM + "/health/liveliness": (200, "I'm alive!"),
        }
        self.answers.update(overrides)
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, headers, timeout))
        base = url.split("?", 1)[0]
        answer = self.answers.get(base)
        if answer is None or answer == "down":
            raise OSError("synthetic outage")
        status, body = answer
        return status, json.dumps(body).encode()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in (
        "ADVISOR_IMPORT_WIZARD_URL",
        "IMPORT_WIZARD_TOKEN",
        "IMPORT_WIZARD_TOKEN_FILE",
        "ADVISOR_PI_URL",
        "PI_WIDGET_BACKEND_TOKEN",
        "PI_WIDGET_BACKEND_TOKEN_FILE",
        "LITELLM_BASE_URL",
        "LITELLM_API_KEY",
        "LITELLM_API_KEY_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    trust.reset_cache()
    yield
    trust.reset_cache()


@pytest.fixture
def configured(monkeypatch, tmp_path):
    token_file = tmp_path / "iw_token"
    token_file.write_text(IW_TOKEN + "\n", encoding="utf-8")
    monkeypatch.setenv("ADVISOR_IMPORT_WIZARD_URL", IW + "/")
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("ADVISOR_PI_URL", PI)
    monkeypatch.setenv("PI_WIDGET_BACKEND_TOKEN", PI_TOKEN)
    monkeypatch.setenv("LITELLM_BASE_URL", LLM)
    monkeypatch.setenv("LITELLM_API_KEY", "synthetic-llm-key")
    stack = FakeStack()
    monkeypatch.setattr(settings_status, "HTTP_GET", stack)
    return stack


def bar(**params) -> str:
    return widgets.REGISTRY["adv_context_bar"].render(params)


def household_param() -> dict:
    manifest = widgets.widgets_manifest()
    params = {p["paramName"]: p for p in manifest["adv_context_bar"]["params"]}
    return params["household_id"]


# --- empty config ------------------------------------------------------------
def test_empty_config_shows_not_configured_never_constants(monkeypatch):
    calls = []
    monkeypatch.setattr(
        settings_status, "HTTP_GET", lambda *a: calls.append(a) or (200, b"[]")
    )
    text = bar()
    assert "Coverage: not configured" in text
    assert "Freshness: not configured" in text
    assert "Reviewed: not configured" in text
    assert "Route: not configured" in text
    for constant in ("8 of 9", "6 fresh", "7 reviewed", "local/private", "SYNTHETIC"):
        assert constant not in text
    assert calls == []  # nothing configured: nothing is called
    param = household_param()
    assert param["options"] == [
        {"label": "households not configured", "value": trust.NO_HOUSEHOLD}
    ]
    assert param["value"] == trust.NO_HOUSEHOLD


def test_scenarios_are_baseline_only():
    manifest = widgets.widgets_manifest()
    params = {p["paramName"]: p for p in manifest["adv_context_bar"]["params"]}
    assert [o["value"] for o in params["scenario"]["options"]] == ["baseline"]


# --- synthetic fixtures (hand-computed) --------------------------------------
def test_synthetic_counts_match_hand_computed(configured):
    text = bar(household_id="jain-household", as_of="2026-11-30")
    # 9 counted accounts, 2 with no data on file -> 7 with accepted data.
    assert "Coverage: 7 of 9 accounts with accepted data · 1 excluded · 1 stale" in text
    # 3 fresh, 1 stale, 1 neither (plan-limited).
    assert "Freshness: 🟢 3 fresh 🟠 1 stale ⚪ 1 other" in text
    assert "Reviewed: ✅ 5 accepted (2026) · 🔶 2 need review" in text
    assert "Route: 🔒 claude-sonnet-5.5" in text or "Route: 🔒 " in text
    assert "**jain-household**" in text
    assert "SYNTHETIC" not in text
    # No account name from the coverage source leaks into the bar.
    for name in ("Old Card", "Joint Brokerage", "HSA", "Roth"):
        assert name not in text


def test_calls_carry_token_timeout_and_scope(configured):
    bar(household_id="jain-household", as_of="2026-11-30")
    by_path = {urlsplit(u).path: (u, h, t) for u, h, t in configured.calls}
    url, headers, timeout = by_path["/advisor/accounts/coverage"]
    assert headers["Authorization"] == f"Bearer {IW_TOKEN}"
    assert parse_qs(urlsplit(url).query)["as_of"] == ["2026-11-30"]
    assert 0 < timeout <= trust.TIMEOUT
    url, headers, _ = by_path["/pi/ops/freshness"]
    assert headers["Authorization"] == f"Bearer {PI_TOKEN}"
    assert parse_qs(urlsplit(url).query)["raw"] == ["true"]
    backends = [t for u, _h, t in configured.calls if u.startswith((IW, PI))]
    assert backends and all(0 < t <= trust.TIMEOUT for t in backends)
    # The route probe uses the Settings & Health timeout.
    assert all(t <= settings_status.TIMEOUT for _u, _h, t in configured.calls)


def test_header_lists_configured_households_masked(configured):
    param = household_param()
    assert param["options"] == [
        {"label": "jain-household", "value": "jain-household"},
        {"label": "Account (****1234)", "value": "fam-4111-1111-1234"},
    ]
    assert param["value"] == "jain-household"
    groups = [
        g
        for app in apps.build_apps()
        for g in app.get("groups", [])
        if g.get("paramName") == "household_id"
    ]
    assert groups and all(g["defaultValue"] == "jain-household" for g in groups)
    text = bar(household_id="fam-4111-1111-1234")
    assert "4111" not in text and "****1234" in text


def test_unmasked_household_labels_are_masked_here(configured):
    configured.answers[IW + "/options/households"] = (
        200,
        [{"label": "fam 4111 1111 9876", "value": "fam-x"}],
    )
    (opt,) = household_param()["options"]
    assert "4111" not in opt["label"] and opt["label"].endswith("9876")


def test_no_household_configured(configured):
    configured.answers[IW + "/options/households"] = (200, [])
    param = household_param()
    assert param["options"] == [
        {"label": "no household configured", "value": trust.NO_HOUSEHOLD}
    ]
    assert "no household configured" in bar(household_id=trust.NO_HOUSEHOLD)


# --- a source down -----------------------------------------------------------
def test_one_source_down_marks_only_that_field(configured):
    configured.answers[PI + "/pi/ops/freshness"] = "down"
    text = bar()
    assert "Freshness: unavailable" in text
    assert "Coverage: 7 of 9" in text and "Reviewed: ✅ 5" in text


def test_import_wizard_errors_are_unavailable(configured):
    for path in ("/advisor/accounts/coverage", "/w/kpis", "/options/households"):
        configured.answers[IW + path] = (500, {"detail": "boom"})
    text = bar()
    assert "Coverage: unavailable" in text and "Reviewed: unavailable" in text
    assert household_param()["options"] == [
        {"label": "household list unavailable", "value": trust.NO_HOUSEHOLD}
    ]


def test_malformed_answers_are_unavailable(configured):
    configured.answers[IW + "/advisor/accounts/coverage"] = (200, "garbage")
    configured.answers[IW + "/w/kpis"] = (200, [{"label": "Inbox", "value": 1}])
    configured.answers[PI + "/pi/ops/freshness"] = (200, [{"state": "unavailable"}])
    text = bar()
    assert "Coverage: unavailable" in text
    assert "Reviewed: unavailable" in text
    assert "Freshness: unavailable" in text


def test_unknown_coverage_states(configured):
    configured.answers[IW + "/advisor/accounts/coverage"] = (
        200,
        "**As of 2026-11-30** (valuation date)  \n"
        "No accounts registered yet: coverage is unknown.",
    )
    assert "Coverage: unknown (no accounts registered)" in bar()
    configured.answers[IW + "/advisor/accounts/coverage"] = (
        200,
        "**As of 2026-11-30**  \nAccount register unavailable: coverage cannot be shown.",
    )
    assert "Coverage: unavailable" in bar()


def test_route_down_is_unavailable(configured):
    configured.answers[LLM + "/health/liveliness"] = "down"
    assert "Route: unavailable" in bar()


def test_logs_carry_states_only(configured, caplog):
    caplog.set_level(logging.DEBUG)
    household_param()
    bar(household_id="jain-household")
    logged = caplog.text
    assert "jain-household" not in logged and IW_TOKEN not in logged
    assert "4111" not in logged and "Old Card" not in logged


def test_health_does_not_call_backends(configured, monkeypatch, tmp_path):
    token_file = tmp_path / "demo_token"
    token_file.write_text(DEMO_TOKEN, encoding="utf-8")
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN_FILE", str(token_file))
    client = TestClient(app_module.app)
    configured.calls.clear()
    assert client.get("/health").status_code == 200
    assert configured.calls == []


def test_compose_wires_the_trust_bar_sources():
    from pathlib import Path  # noqa: PLC0415

    compose = (Path(__file__).resolve().parents[2] / "compose.yaml").read_text(
        encoding="utf-8"
    )
    svc = compose.split("\n  advisor-demo:\n", 1)[1].split("\n  # ---", 1)[0]
    assert "      - import_wizard_token" in svc
    assert "IMPORT_WIZARD_TOKEN_FILE: /run/secrets/import_wizard_token" in svc
    assert "ADVISOR_IMPORT_WIZARD_URL: http://import-wizard:6140" in svc
    assert "ADVISOR_PI_URL: http://portfolio-intel-ux:6120" in svc
    assert "/generated.env" in svc and "/runtime.env" not in svc


def test_non_200_with_a_valid_body_is_unavailable(configured):
    configured.answers[IW + "/w/kpis"] = (403, KPIS)
    configured.answers[IW + "/advisor/accounts/coverage"] = (503, COVERAGE_MD)
    configured.answers[PI + "/pi/ops/freshness"] = (401, FRESHNESS_ROWS)
    text = bar()
    assert "Coverage: unavailable" in text and "Reviewed: unavailable" in text
    assert "Freshness: unavailable" in text

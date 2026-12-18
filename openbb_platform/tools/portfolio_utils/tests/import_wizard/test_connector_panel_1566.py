"""Fidelity connection panel (FS-025 #1566): status, mapping review, owner gate.

Synthetic values only. No SnapTrade, broker or database access: the control
plane, the mapping engine and the mirror reader are in-memory fakes.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard import (
    connector_panel as cp,
    owner_auth,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    mapping as mp,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.portfolio_db.read_api.errors import Unavailable
from portfolio_utils.snaptrade_cache.read_api.service import MirrorScope, account_ref

from ..portfolio_db.snapshot_fakes import FakeConn

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-0123456789"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
BINDING = "30000000-0000-4000-8000-000000000001"
REF_KEY = b"k" * 32 + b"synthetic-ref-key"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
# Canaries: must never appear in any panel response or log line.
REMOTE_ID = "rem-acct-canary-7777"
FULL_NUMBER = "Z99887766"
BALANCE = "8675309.17"


def _rec(remote: str, number: str, **kw) -> mp.DiscoveredAccount:
    base = dict(
        binding_id=BINDING,
        provider_account_id=remote,
        connection_id="conn-1",
        institution_name="Fidelity",
        masked_number=number,
        account_type="Individual",
        category="investment",
        status="open",
        currency="USD",
    )
    base.update(kw)
    return mp.DiscoveredAccount(**base)


class FakeMirror:
    """MirrorReadService-shaped reader (envelopes as the real service builds)."""

    def __init__(self, fail: bool = False, endless: bool = False) -> None:
        self.fail = fail
        self.endless = endless
        self.calls: list[str] = []

    def coverage(self, scope, cursor=None, limit=100):
        self.calls.append("coverage")
        if self.fail:
            raise Unavailable()
        ref = account_ref(scope.ref_key, BINDING, REMOTE_ID)
        if self.endless:
            return {"data": [], "pagination": {"next_cursor": "more"}}
        if cursor is None:
            # first page: newest record only, the rest on the next page
            return {
                "data": [
                    {
                        "account_ref": ref,
                        "resource": "positions",
                        "state": "complete",
                        "complete_through": "2026-12-16",
                    }
                ],
                "pagination": {"next_cursor": "page-2"},
            }
        return {
            "pagination": {"next_cursor": None},
            "data": [
                {
                    "account_ref": ref,
                    "resource": "positions",
                    "state": "incomplete",
                    "complete_through": None,
                },
                {
                    "account_ref": ref,
                    "resource": "transactions",
                    "state": "incomplete",
                    "complete_through": None,
                },
            ],
            ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
        }

    def sync_status(self, scope, limit=100):
        self.calls.append("sync_status")
        if self.fail:
            raise Unavailable()
        return {
            "data": [
                {"id": "r2", "state": "queued", "error_class": None},
                {"id": "r1", "state": "failed", "error_class": "rate_limited"},
            ],
            "meta": {
                "summary": {
                    "provider": "snaptrade",
                    "read_only": True,
                    "state_counts": {"complete": 3, "failed": 1},
                    "last_success_at": "2026-12-16T10:00:00Z",
                }
            },
        }


class Harness:
    def __init__(self, client, engine, sources, control_repo) -> None:
        self.client = client
        self.engine = engine
        self.sources = sources
        self.control_repo = control_repo

    def login(self) -> dict[str, str]:
        res = self.client.post(
            "/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH
        )
        assert res.status_code == 200, res.text
        cookie = res.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        self.client.cookies.clear()
        return {
            **AUTH,
            "Cookie": f"{owner_auth.COOKIE_NAME}={cookie}",
            owner_auth.CSRF_HEADER: res.json()["csrf_token"],
        }

    def ref(self, remote: str = REMOTE_ID) -> str:
        return account_ref(REF_KEY, BINDING, remote)


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> Harness:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wizard = Wizard(store, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BINDING, OWNER, "snaptrade", "consent_required"))
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue())
    engine = mp.MappingEngine(mp.InMemoryMappingRepository())
    engine.register_existing_account(
        mp.CanonicalAccount(
            id="acct-csv-1",
            owner_id=OWNER,
            household_id="hh-1",
            account_kind="investment",
            institution="Fidelity",
            masked_label="Fidelity Individual ****1234",
            base_currency="USD",
            account_type="Individual",
        )
    )
    engine.discover(
        OWNER,
        [_rec(REMOTE_ID, "****1234"), _rec("rem-acct-canary-8888", "****5678")],
        now=NOW,
    )
    sources = cp.PanelSources(
        control=lambda: control,
        mapping=engine,
        mirror=FakeMirror(),
        scope=MirrorScope(OWNER, BINDING, REF_KEY),
    )
    app = create_app(wizard, control=control, panel=sources, clock=lambda: NOW)
    return Harness(TestClient(app), engine, sources, repo)


def _assert_no_canaries(text: str) -> None:
    for canary in (REMOTE_ID, "rem-acct-canary-8888", FULL_NUMBER, BALANCE, BINDING):
        assert canary not in text, canary
    assert OWNER_SECRET not in text and str(REF_KEY) not in text


# -- widgets and route contract ---------------------------------------------


def test_manifest_declares_both_panel_widgets_with_ai_retrieval_off() -> None:
    manifest = widgets_manifest()
    for wid in ("snaptrade_status", "snaptrade_accounts"):
        spec = manifest[wid]
        assert spec["disableRetrievalForCopilot"] is True, wid
        assert spec["type"] == "table"
        assert "/" + spec["endpoint"] in cp.PANEL_PATHS
        fields = {c["field"] for c in spec["data"]["table"]["columnsDefs"]}
        assert fields, wid
    assert manifest["snaptrade_status"]["endpoint"] == cp.STATUS_PATH.lstrip("/")
    assert manifest["snaptrade_accounts"]["endpoint"] == cp.ACCOUNTS_PATH.lstrip("/")


def test_status_row_has_every_column_the_widget_shows(h: Harness) -> None:
    res = h.client.get(cp.STATUS_PATH, headers=AUTH)
    assert res.status_code == 200
    rows = res.json()
    assert isinstance(rows, list) and len(rows) == 1
    cols = widgets_manifest()["snaptrade_status"]["data"]["table"]["columnsDefs"]
    assert {c["field"] for c in cols} <= set(rows[0])


def test_status_shows_connection_freshness_and_coverage(h: Harness) -> None:
    row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert row["provider"] == "snaptrade" and row["read_only"] is True
    assert row["source"] == cp.SOURCE_LABEL
    assert row["configured"] is True
    assert row["connection_state"] == "consent_required"
    assert row["blocked"] is True and row["blocked_reason"]
    assert row["last_successful_retrieval_at"] == "2026-12-16T10:00:00Z"
    assert row["freshness"] == "fresh"
    # provider data date (complete coverage), separate from the fetch time
    assert row["data_as_of"] == "2026-12-16"
    assert row["error_category"] == "rate_limited"
    # newest record per (account, resource): positions complete, txns not
    assert row["coverage_complete"] == 1 and row["coverage_incomplete"] == 1
    assert row["approved_accounts"] == 0 and row["excluded_accounts"] == 2
    assert row["operational_counts"] == {
        "sync_runs": 4,
        "failed_sync_runs": 1,
        "pending_review_items": 2,
    }
    assert row["mirror"] == "connected" and row["owner_controls"] == "ready"
    assert row["billable_operations"] == "blocked"
    assert ai_privacy.CLASSIFICATION_KEY not in row  # operational, not financial


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (None, "never"),
        (35, "fresh"),
        (35.99, "fresh"),
        (36, "warn"),
        (37, "warn"),
        (71.99, "warn"),
        (72, "escalate"),
        (73, "escalate"),
    ],
)
def test_freshness_thresholds_follow_prd_16(age, expected) -> None:
    last = None if age is None else NOW - timedelta(hours=age)
    assert cp.freshness(last, NOW) == expected


def test_panel_uses_the_shared_freshness_constants() -> None:
    from portfolio_utils.portfolio_db import freshness as shared  # noqa: PLC0415

    # No private copy of the thresholds (#1620): the panel reads the shared one.
    assert not hasattr(cp, "WARN_AFTER") and not hasattr(cp, "STALE_AFTER")
    just_warn = NOW - shared.WARN_AFTER
    just_escalate = NOW - shared.ESCALATE_AFTER
    assert cp.freshness(just_warn, NOW) == "warn"
    assert cp.freshness(just_escalate, NOW) == "escalate"
    assert cp.freshness(NOW + timedelta(minutes=5), NOW) is None  # future: unknown


def test_unknown_is_not_zero_when_sources_are_missing(h: Harness) -> None:
    h.sources.mirror = None
    h.sources.mapping = None
    row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert row["mirror"] == "not_configured"
    assert row["coverage_complete"] is None and row["approved_accounts"] is None
    # no control timestamp and no mirror: freshness is unknown, not "never"
    assert row["error_category"] is None and row["freshness"] is None
    assert row["data_as_of"] is None
    assert row["operational_counts"] == {}


def test_mirror_outage_shows_unavailable_and_logs_class_only(h, caplog) -> None:
    h.sources.mirror = FakeMirror(fail=True)
    with caplog.at_level(logging.INFO, logger=cp.LOG.name):
        row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert row["mirror"] == "unavailable" and row["coverage_complete"] is None
    assert any("Unavailable" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("cls", "category"),
    [(None, "none"), ("auth", "auth"), ("acct Z99887766 bad", "unknown")],
)
def test_error_category_is_generic(cls, category) -> None:
    assert cp.error_category(cls) == category


def test_status_get_never_enqueues_or_changes_policy(h: Harness) -> None:
    before = h.control_repo.current_epoch(OWNER)
    row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert row["queued_jobs"] == 0
    assert h.control_repo.current_epoch(OWNER) == before


# -- mapping review ----------------------------------------------------------


def test_review_lists_accounts_excluded_by_default_and_masked(h: Harness) -> None:
    res = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert res.status_code == 200
    rows = res.json()
    assert len(rows) == 2
    for row in rows:
        assert row["state"] == "excluded" and row["included"] is False
        assert row["review"] == "mapping_required"
        assert row[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
        assert row["account_ref"].startswith("acct_")
    first = next(r for r in rows if r["account_ref"] == h.ref())
    assert first["account"] == "Fidelity Individual ****1234"
    assert first["suggested_account_id"] == "acct-csv-1"
    assert "masked_suffix: match (weak)" in first["evidence"]
    assert first["coverage"] == (
        "positions: complete through 2026-12-16; transactions: incomplete"
    )
    _assert_no_canaries(res.text)


def test_review_with_no_discoveries_is_an_empty_table(h: Harness) -> None:
    h.sources.mapping = mp.MappingEngine(mp.InMemoryMappingRepository())
    res = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert res.status_code == 200 and res.json() == []


def test_unknown_coverage_is_not_shown_as_none(h: Harness) -> None:
    h.sources.mirror = FakeMirror(fail=True)
    rows = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    assert all(r["coverage"].startswith("unknown") for r in rows)


def test_coverage_beyond_the_page_cap_is_unknown(h: Harness) -> None:
    h.sources.mirror = FakeMirror(endless=True)
    row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert row["coverage_complete"] is None and row["coverage_incomplete"] is None


def test_review_columns_exist_in_rows(h: Harness) -> None:
    row = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()[0]
    cols = widgets_manifest()["snaptrade_accounts"]["data"]["table"]["columnsDefs"]
    assert {c["field"] for c in cols} <= set(row)


def test_review_without_mapping_store_fails_closed(h: Harness) -> None:
    h.sources.mapping = None
    res = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert res.status_code == 503


def test_unknown_provider_is_not_found(h: Harness) -> None:
    for path in (cp.STATUS_PATH, cp.ACCOUNTS_PATH):
        res = h.client.get(path.replace("snaptrade", "other"), headers=AUTH)
        assert res.status_code == 404


def test_routes_are_registered_as_provider_templates(h: Harness) -> None:
    paths = {getattr(r, "path", "") for r in h.client.app.routes}
    assert {cp.STATUS_ROUTE, cp.ACCOUNTS_ROUTE, cp.DECISION_ROUTE} <= paths
    assert not [p for p in paths if "snaptrade" in p]


def test_read_routes_need_the_widget_token(h: Harness) -> None:
    for path in (cp.STATUS_PATH, cp.ACCOUNTS_PATH):
        assert h.client.get(path).status_code == 401


# -- owner-gated decisions ----------------------------------------------------


def _decide(h: Harness, headers, body, ref=None):
    path = cp.DECISION_PATH.format(account_ref=ref or h.ref())
    return h.client.post(path, json=body, headers=headers)


def test_owner_accepts_with_session_and_csrf(h: Harness) -> None:
    owner = h.login()
    res = _decide(
        h, owner, {"action": "map_existing", "target_account_id": "acct-csv-1"}
    )
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "included"
    row = next(
        r
        for r in h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
        if r["account_ref"] == h.ref()
    )
    assert row["included"] is True and row["review"] == "decided"
    assert row["mapped_to"] == "Fidelity Individual ****1234"
    status = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert status["approved_accounts"] == 1 and status["excluded_accounts"] == 1


def test_owner_can_exclude_again(h: Harness) -> None:
    owner = h.login()
    _decide(h, owner, {"action": "map_existing", "target_account_id": "acct-csv-1"})
    res = _decide(h, owner, {"action": "exclude"})
    assert res.status_code == 200 and res.json()["state"] == "excluded"


def test_include_new_creates_a_masked_canonical_account(h: Harness) -> None:
    owner = h.login()
    res = _decide(
        h,
        owner,
        {"action": "include_new", "household_id": "hh-1"},
        ref=h.ref("rem-acct-canary-8888"),
    )
    assert res.status_code == 200, res.text
    _assert_no_canaries(res.text)


@pytest.mark.parametrize(
    "drop", ["cookie", "csrf", "both"], ids=["no-cookie", "no-csrf", "token-only"]
)
def test_decision_refused_without_owner_session_or_csrf(h, drop) -> None:
    owner = h.login()
    headers = dict(owner)
    if drop in ("cookie", "both"):
        headers.pop("Cookie")
    if drop in ("csrf", "both"):
        headers.pop(owner_auth.CSRF_HEADER)
    res = _decide(h, headers, {"action": "include_new", "household_id": "hh-1"})
    assert res.status_code == 403
    assert h.engine.included_account_ids(OWNER) == frozenset()
    assert not h.engine.decisions(OWNER)


def test_decision_refused_with_a_forged_csrf_token(h: Harness) -> None:
    owner = h.login()
    owner[owner_auth.CSRF_HEADER] = "forged"
    res = _decide(h, owner, {"action": "include_new", "household_id": "hh-1"})
    assert res.status_code == 403 and not h.engine.decisions(OWNER)


def test_decision_refused_without_the_widget_token(h: Harness) -> None:
    owner = h.login()
    owner.pop("Authorization")
    res = _decide(h, owner, {"action": "include_new", "household_id": "hh-1"})
    assert res.status_code == 401 and not h.engine.decisions(OWNER)


def test_decision_refused_when_owner_controls_are_not_configured(h, monkeypatch):
    owner = h.login()
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, "00000000-0000-4000-8000-0000000000ff")
    res = _decide(h, owner, {"action": "include_new", "household_id": "hh-1"})
    assert res.status_code == 403 and not h.engine.decisions(OWNER)


def test_the_owner_comes_from_the_session_not_the_body(h: Harness) -> None:
    owner = h.login()
    res = _decide(
        h,
        owner,
        {"action": "include_new", "household_id": "hh-1", "owner_id": "intruder"},
    )
    assert res.status_code == 200
    assert all(d.owner_id == OWNER for d in h.engine.decisions(OWNER))


def test_get_on_the_decision_route_is_not_a_mutation(h: Harness) -> None:
    owner = h.login()
    res = h.client.get(cp.DECISION_PATH.format(account_ref=h.ref()), headers=owner)
    assert res.status_code == 405 and not h.engine.decisions(OWNER)


@pytest.mark.parametrize(
    "body",
    [
        {"action": "trade"},
        {"action": "map_existing", "target_account_id": "x" * 200},
        {"action": "include_new", "base_currency": "dollars"},
        {"action": ["exclude"]},
    ],
)
def test_bad_decisions_are_rejected(h, body) -> None:
    owner = h.login()
    assert _decide(h, owner, body).status_code == 422
    assert not h.engine.decisions(OWNER)


def test_unknown_or_malformed_handle_is_not_found(h: Harness) -> None:
    owner = h.login()
    for ref in ("acct_" + "0" * 24, REMOTE_ID):
        res = _decide(h, owner, {"action": "exclude"}, ref=ref)
        assert res.status_code == 404
        _assert_no_canaries(res.text)


def test_engine_refusal_is_a_reason_code(h, caplog) -> None:
    owner = h.login()
    with caplog.at_level(logging.INFO, logger=cp.LOG.name):
        res = _decide(h, owner, {"action": "map_existing", "target_account_id": "nope"})
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "target_account_not_found"
    _assert_no_canaries(res.text + caplog.text)


def test_logs_carry_no_identifiers_or_values(h, caplog) -> None:
    owner = h.login()
    with caplog.at_level(logging.DEBUG):
        h.client.get(cp.STATUS_PATH, headers=AUTH)
        h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
        _decide(h, owner, {"action": "include_new", "household_id": "hh-1"})
    _assert_no_canaries(caplog.text)
    assert "****1234" not in caplog.text


# -- default wiring ----------------------------------------------------------


def test_default_sources_fail_closed_without_mirror_settings(monkeypatch) -> None:
    for name in (
        "PDP_MIRROR_API_OWNER_ID",
        "PDP_MIRROR_API_BINDING_ID",
        "PDP_MIRROR_API_REF_KEY",
        "PDP_MIRROR_API_REF_KEY_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    sources = cp.default_sources(lambda: None)  # type: ignore[arg-type,return-value]
    assert sources.mirror is None and sources.scope is None
    assert sources.mapping is None


def test_default_sources_refuse_a_mirror_bound_to_another_owner(monkeypatch):
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    monkeypatch.setenv(
        "PDP_MIRROR_API_OWNER_ID", "00000000-0000-4000-8000-0000000000ff"
    )
    monkeypatch.setenv("PDP_MIRROR_API_BINDING_ID", BINDING)
    monkeypatch.setenv("PDP_MIRROR_API_REF_KEY", REF_KEY.decode())
    sources = cp.default_sources(lambda: None)  # type: ignore[arg-type,return-value]
    assert sources.scope is None and sources.mirror is None


# -- #1566 review round 2: masking, data-as-of, pending, freshness, epoch --


def test_provider_free_text_in_the_label_is_masked(h: Harness) -> None:
    h.engine.discover(
        OWNER,
        [_rec("rem-acct-canary-9999", "****4321", account_type=f"IRA {FULL_NUMBER}")],
        now=NOW,
    )
    res = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert res.status_code == 200
    assert "99887766" not in res.text
    row = next(
        r for r in res.json() if r["account_ref"] == h.ref("rem-acct-canary-9999")
    )
    assert row["account"].startswith("Fidelity IRA")


def test_mirror_outage_without_control_timestamp_is_unknown_freshness(h) -> None:
    h.sources.mirror = FakeMirror(fail=True)
    row = h.client.get(cp.STATUS_PATH, headers=AUTH).json()[0]
    assert row["freshness"] is None and row["last_successful_retrieval_at"] is None


def test_connected_mirror_without_any_success_is_never(h) -> None:
    assert cp.freshness(None, NOW, known=True) == "never"
    assert cp.freshness(None, NOW, known=False) is None


def test_decision_is_pending_then_confirmed_by_the_next_read(h: Harness) -> None:
    owner = h.login()
    res = _decide(h, owner, {"action": "exclude"})
    assert res.status_code == 200
    assert res.json()["decision_status"] == "pending"
    rows = {
        r["account_ref"]: r for r in h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    }
    assert rows[h.ref()]["decision_status"] == "confirmed"
    again = {
        r["account_ref"]: r for r in h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    }
    assert again[h.ref()]["decision_status"] == "settled"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(5, "pending (5 s)"), (25, "pending in background (25 s)")],
)
def test_unconfirmed_decision_shows_pending_with_elapsed_time(seconds, expected):
    sources = cp.PanelSources(control=lambda: None)  # type: ignore[arg-type]
    sources.pending[(OWNER, "k")] = ("included", NOW)
    status = cp._decision_status(  # pylint: disable=protected-access
        sources, OWNER, "k", "excluded", NOW + timedelta(seconds=seconds)
    )
    assert status.startswith(expected)
    assert (OWNER, "k") in sources.pending


def test_decision_bumps_the_policy_epoch(h: Harness) -> None:
    before = h.control_repo.current_epoch(OWNER)
    owner = h.login()
    res = _decide(
        h, owner, {"action": "map_existing", "target_account_id": "acct-csv-1"}
    )
    assert res.status_code == 200
    after = h.control_repo.current_epoch(OWNER)
    assert after == before + 2 == res.json()["policy_epoch"]
    assert h.control_repo.epochs[-1][2] == "mapping_decision"


def test_refused_decision_leaves_the_epoch_advanced_and_errors(h: Harness) -> None:
    """The pre-decision fence stays: an extra bump only stales batches."""
    before = h.control_repo.current_epoch(OWNER)
    owner = h.login()
    res = _decide(h, owner, {"action": "map_existing", "target_account_id": "nope"})
    assert res.status_code == 409 and not h.engine.decisions(OWNER)
    assert h.control_repo.current_epoch(OWNER) == before + 1


def test_epoch_bump_failure_leaves_no_decision(h, monkeypatch) -> None:
    def broken(_change):
        raise RuntimeError("store down")

    monkeypatch.setattr(h.control_repo, "commit_change", broken)
    owner = h.login()
    res = _decide(h, owner, {"action": "exclude"})
    assert res.status_code == 503
    assert not h.engine.decisions(OWNER)
    assert "store down" not in res.text
    # #1695 review: nothing was recorded, so a repeat is safe
    assert res.json()["code"] == "unavailable"
    assert res.json()["retryable"] is True


def test_second_fence_failure_is_partially_applied_and_not_retryable(
    h, monkeypatch
) -> None:
    """#1695 review: the decision stands, so the 503 must not invite a repeat."""
    original = h.control_repo.commit_change
    calls = {"n": 0}

    def second_fails(change):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("store down")
        return original(change)

    monkeypatch.setattr(h.control_repo, "commit_change", second_fails)
    owner = h.login()
    res = _decide(h, owner, {"action": "exclude"})
    assert res.status_code == 503
    assert h.engine.decisions(OWNER)  # recorded before the second fence
    body = res.json()
    assert body["code"] == "partially_applied"
    assert body["retryable"] is False
    assert "store down" not in res.text


def test_decision_is_bracketed_by_two_epoch_bumps(h: Harness) -> None:
    calls: list[str] = []
    original_commit = h.control_repo.commit_change
    original_decide = h.engine.decide

    def commit(change):
        calls.append(f"bump:{change.reason_class}")
        return original_commit(change)

    def decide(req, now):
        calls.append("decide")
        return original_decide(req, now=now)

    h.control_repo.commit_change = commit  # type: ignore[method-assign]
    h.engine.decide = decide  # type: ignore[method-assign]
    owner = h.login()
    assert _decide(h, owner, {"action": "exclude"}).status_code == 200
    assert calls == ["bump:mapping_decision", "decide", "bump:mapping_decision"]


def test_decision_without_a_connector_binding_is_refused(h: Harness) -> None:
    h.control_repo.bindings.clear()
    owner = h.login()
    res = _decide(h, owner, {"action": "exclude"})
    assert res.status_code == 409 and not h.engine.decisions(OWNER)


def test_batch_fetched_under_the_old_mapping_cannot_publish(h: Harness) -> None:
    """The #1569 publisher re-checks the epoch the decision advanced."""
    owner = h.login()
    _decide(h, owner, {"action": "exclude"})  # epoch N: the batch is fetched now
    stale = h.control_repo.current_epoch(OWNER)
    candidate = sp.SnapshotCandidate(
        owner_id=OWNER,
        account_id="0000000b-0000-4000-8000-000000000002",
        resource="positions",
        source_kind="snaptrade",
        valid_as_of=NOW,
        observed_at=NOW,
        completeness="complete_empty",
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:0001",
        policy_epoch=stale,
        positions=(),
    )
    conn = FakeConn()
    conn.seed_epoch(OWNER, stale)
    decision_id = "0000000d-0000-4000-8000-000000000001"
    conn.seed_decision(OWNER, decision_id, candidate.candidate_ref, stale)
    # the owner remaps before the batch publishes: epoch N+1
    _decide(h, owner, {"action": "map_existing", "target_account_id": "acct-csv-1"})
    conn.seed_epoch(OWNER, h.control_repo.current_epoch(OWNER))
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, candidate, approval_ref=decision_id)
    assert info.value.code == "policy_epoch_changed"

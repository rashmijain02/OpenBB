"""PDP status-only summary for MCP (#1690).

Synthetic values only. The summary reads aggregates through the read-only
``pdp_reader`` settings path and returns operational status: connector state,
freshness class, coverage counts, consent state, pending approvals, erasure
fence and the rolled-back flag. No amount, symbol, quantity, account or owner
identifier, and no exception text.
"""

# ruff: noqa: D101, D102, D103, D105, S105, S106
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from portfolio_utils.portfolio_db import freshness
from portfolio_utils.portfolio_db.read_api import status as status_mod
from portfolio_utils.portfolio_db.read_api.errors import Unavailable
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository

OWNER = "00000000-0000-4000-8000-000000000001"
ACCOUNT = "10000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 12, 17, 12, 0, 0)
ALIAS_RE = re.compile(r"\b(?:FROM|JOIN)\s+([a-z_]+)\s+([a-z])\b", re.IGNORECASE)
CANARY = "CANARY-9f3a"
ENV = {
    "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
    "PDP_PORTFOLIO_DB_PORT": "1",
    "PDP_PORTFOLIO_DB_USER": "nobody",
    "PDP_PORTFOLIO_DB_PASSWORD": CANARY,
    "PDP_PORTFOLIO_DB_NAME": "openbb_portfolio",
    "PDP_PORTFOLIO_DB_TLS": "disabled",
    "PDP_READ_API_OWNER_ID": OWNER,
}


def _gen(kind, resource, completeness, age_h, newer=0, published_age_h=None):
    retrieved = None if age_h is None else NOW - timedelta(hours=age_h)
    published_h = age_h if published_age_h is None else published_age_h
    return {
        "account_kind": kind,
        "resource": resource,
        "completeness": completeness,
        "retrieved_at": retrieved,
        "published_at": NOW - timedelta(hours=published_h or 0),
        "newer_published": newer,
    }


class FakeStatusSession:
    """Answers the status queries from synthetic aggregates."""

    def __init__(self, data):
        self.data = data
        self.calls: list[tuple[str, tuple]] = []

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, args))
            value = self.data[name]
            if isinstance(value, Exception):
                raise value
            return value

        return call


class FakeRepo:
    def __init__(self, data=None, error=None):
        self.data = data
        self.error = error
        self.session_obj = None

    @contextmanager
    def session(self):
        if self.error is not None:
            raise self.error
        self.session_obj = FakeStatusSession(self.data)
        yield self.session_obj


def _data(**overrides):
    data = {
        "owner_active": True,
        "binding_state": "ready",
        "consent": (NOW - timedelta(days=10), None),
        "policy_epoch": 7,
        "pending_bindings": 0,
        "account_kinds": {"investment": 2, "deposit": 1},
        "generations": [
            _gen("investment", "positions", "complete", 2),
            _gen("investment", "positions", "complete_empty", 40),
            _gen("investment", "balances", "partial", 80, newer=1),
            _gen("deposit", "balances", "complete", 1),
            _gen("investment", "activities", None, None, published_age_h=3),
        ],
        "erasure_tombstones": 0,
    }
    data.update(overrides)
    return data


def _status(data=None, error=None, now=NOW):
    service = status_mod.StatusService(
        FakeRepo(data if data is not None else _data(), error), clock=lambda: now
    )
    return service.status(OWNER)


# -- happy path --------------------------------------------------------------


def test_available_status_reports_connector_freshness_coverage_and_flags():
    out = _status()
    assert out["availability"] == "available"
    assert out["provider"] == "snaptrade"
    assert out["read_only"] is True
    assert out["configured"] is True
    assert out["connection_state"] == "ready"
    assert out["blocked"] is False and out["blocked_reason"] is None
    assert out["consent_state"] == "active"
    assert out["pending_approvals"] == "0"
    assert out["erasure_fence"] == "none"
    # #1736 L3: the exact erasure count is not reported; the fence covers it
    assert "erased_bindings" not in out
    # one balances generation is in force after an owner rollback
    assert out["rolled_back"] is True
    # worst class across generations, from the shared rule (80 h escalates)
    assert out["freshness"] == freshness.ESCALATE
    # owner decision 2026-12-18 (#1736): no epoch and no instants, only classes
    for dropped in DROPPED_FIELDS:
        assert dropped not in out
    codes = [w["code"] for w in out["warnings"]]
    # the read API envelope's warning codes, in its order
    assert codes == [
        "rolled_back",
        "incomplete_generation",
        "stale",
        "stale_escalated",
    ]


def test_coverage_per_resource_reports_zero_or_one_plus_buckets():
    cov = {c["resource"]: c for c in _status()["coverage"]}
    assert list(cov) == ["positions", "balances", "activities"]
    pos = cov["positions"]
    # #1736 L2: counts are 0 / 1+ buckets, never exact account numbers
    assert pos["accounts"] == "1+"
    assert pos["cache_states"] == {"hit": "1+", "stale": "1+", "miss": "0"}
    assert pos["completeness"] == {
        "complete": "1+",
        "partial": "0",
        "legacy_unverified": "0",
        "not_recorded": "0",
    }
    assert pos["freshness"] == freshness.WARN
    assert pos["rolled_back"] is False
    bal = cov["balances"]
    assert bal["accounts"] == "1+"
    assert bal["cache_states"] == {"hit": "1+", "stale": "1+", "miss": "1+"}
    assert bal["completeness"]["partial"] == "1+"
    assert bal["rolled_back"] is True and bal["freshness"] == freshness.ESCALATE
    act = cov["activities"]
    # activities have no snapshot: completeness is not recorded, and freshness
    # falls back to the publication instant exactly like the read API
    assert act["completeness"]["not_recorded"] == "1+"
    assert act["cache_states"] == {"hit": "1+", "stale": "0", "miss": "1+"}
    assert act["freshness"] == freshness.FRESH


def _bucket_values(cov):
    yield cov["accounts"]
    yield from cov["cache_states"].values()
    yield from cov["completeness"].values()


@pytest.mark.parametrize("n_accounts", [0, 1, 2, 3, 7, 250])
def test_coverage_never_reveals_exact_account_counts(n_accounts):
    gens = [_gen("investment", "positions", "complete", 1)] * min(n_accounts, 3)
    data = _data(
        account_kinds={"investment": n_accounts, "deposit": n_accounts + 1},
        generations=gens,
    )
    for cov in _status(data)["coverage"]:
        assert set(_bucket_values(cov)) <= set(status_mod.COUNT_BUCKETS)
    # account counts per resource cannot be compared to find non-investment ones
    first = _status(data)["coverage"]
    other = _status(
        _data(account_kinds={"investment": n_accounts, "deposit": 1}, generations=gens)
    )["coverage"]
    if n_accounts:
        assert first == other


def test_verified_empty_generation_is_not_distinguishable_from_a_hit():
    """#1736 L2: no output shows that an account holds no positions."""
    empty = _data(generations=[_gen("investment", "positions", "complete_empty", 1)])
    full = _data(generations=[_gen("investment", "positions", "complete", 1)])
    assert _status(empty) == _status(full)
    pos = _status(empty)["coverage"][0]
    assert "verified-empty" not in pos["cache_states"]
    assert "complete_empty" not in pos["completeness"]
    assert pos["cache_states"]["hit"] == "1+"


def test_no_generation_reads_unknown_freshness_not_fresh():
    out = _status(_data(generations=[]))
    assert out["freshness"] == freshness.UNKNOWN
    assert out["rolled_back"] is False
    assert all(c["freshness"] == freshness.UNKNOWN for c in out["coverage"])


def test_freshness_boundary_is_the_shared_inclusive_rule():
    data = _data(generations=[_gen("investment", "positions", "complete", 36)])
    assert _status(data)["freshness"] == freshness.WARN
    data = _data(generations=[_gen("investment", "positions", "complete", 35.9)])
    assert _status(data)["freshness"] == freshness.FRESH


# -- control plane -----------------------------------------------------------


@pytest.mark.parametrize(
    ("consent", "state", "reason"),
    [
        (None, "none", "consent_required"),
        ((NOW - timedelta(days=10), NOW - timedelta(days=1)), "revoked", None),
        ((NOW - timedelta(days=400), None), "expired", "consent_expired"),
        ((NOW + timedelta(days=1), None), "invalid", "consent_invalid"),
    ],
)
def test_consent_state_has_no_dates_or_ids(consent, state, reason):
    out = _status(_data(consent=consent))
    assert out["consent_state"] == state
    assert out["blocked"] is True
    assert out["blocked_reason"] == (reason or "consent_required")


def test_paused_binding_blocks_with_its_state_and_counts_nothing_private():
    out = _status(_data(binding_state="paused"))
    assert out["connection_state"] == "paused"
    assert out["blocked"] is True and out["blocked_reason"] == "paused"
    assert out["consent_state"] == "active"


def test_binding_in_its_default_state_is_configured_but_unconfigured_state():
    """#1736 clarity: a binding row still in the DDL default state.

    ``configured`` says a binding row exists; ``connection_state`` is the row's
    state; ``blocked`` is the shared gate's verdict, which does not block the
    default state when consent is active.
    """
    out = _status(_data(binding_state="unconfigured"))
    assert out["configured"] is True
    assert out["connection_state"] == "unconfigured"
    assert out["blocked"] is False and out["blocked_reason"] is None


@pytest.mark.parametrize("state", [None, *status_mod.CONNECTION_STATES])
@pytest.mark.parametrize("consent", [None, "revoked", "expired", "invalid", "active"])
def test_blocked_reason_is_always_a_known_gate_reason(state, consent):
    consents = {
        None: None,
        "revoked": (NOW - timedelta(days=10), NOW - timedelta(days=1)),
        "expired": (NOW - timedelta(days=400), None),
        "invalid": (NOW + timedelta(days=1), None),
        "active": (NOW - timedelta(days=1), None),
    }
    out = _status(_data(binding_state=state, consent=consents[consent]))
    assert out["blocked_reason"] in (None, *status_mod.BLOCKED_REASONS)
    assert out["blocked"] is (out["blocked_reason"] is not None)


def test_blocked_reasons_cover_every_gate_reason():
    from portfolio_utils.portfolio_db import connector_control

    assert set(connector_control.BLOCKING_STATES) <= set(status_mod.BLOCKED_REASONS)
    for reason in ("unconfigured", "consent_required", "consent_expired"):
        assert reason in status_mod.BLOCKED_REASONS


def test_warning_messages_are_the_fixed_set():
    data = _data(
        generations=[
            _gen("investment", "positions", "legacy_unverified", 100, newer=1),
            _gen("investment", "balances", "partial", 40),
        ]
    )
    out = _status(data)
    codes = {w["code"] for w in out["warnings"]}
    assert codes == set(status_mod.WARNING_CODES)
    for w in out["warnings"]:
        assert w["message"] in status_mod.WARNING_MESSAGES


def test_unconfigured_connector():
    out = _status(_data(binding_state=None, consent=None))
    assert out["configured"] is False
    assert out["connection_state"] == "unconfigured"
    assert out["blocked_reason"] == "unconfigured"


def test_pending_approvals_and_erasure_fence():
    out = _status(_data(pending_bindings=1, erasure_tombstones=2))
    assert out["pending_approvals"] == "1+"
    assert out["erasure_fence"] == "active"
    assert "erased_bindings" not in out
    # one tombstone or many reads the same
    assert out == _status(_data(pending_bindings=1, erasure_tombstones=1))


@pytest.mark.parametrize("pending", [1, 2, 9])
def test_pending_approvals_is_a_bucket_never_a_count(pending):
    out = _status(_data(pending_bindings=pending))
    assert out["pending_approvals"] == "1+"
    assert _status(_data(pending_bindings=0))["pending_approvals"] == "0"


def test_policy_epoch_is_not_revealed():
    """#1736 owner decision: no epoch value, count or ordering is reported."""
    assert _status(_data(policy_epoch=7)) == _status(_data(policy_epoch=8))
    assert _status(_data(policy_epoch=0)) == _status(_data(policy_epoch=10**6))
    assert "epoch" not in status_mod.STATUS_QUERIES


def test_retrieval_and_publication_instants_are_not_revealed():
    """Only the freshness class is reported, never an instant."""
    a = _data(generations=[_gen("investment", "positions", "complete", 1)])
    b = _data(generations=[_gen("investment", "positions", "complete", 20)])
    assert _status(a) == _status(b)
    text = json.dumps(_status(a), default=str)
    assert not re.search(r"\d{4}-\d{2}-\d{2}", text)


def test_unreadable_tombstones_report_unknown_fence_not_none():
    out = _status(_data(erasure_tombstones=None))
    assert out["availability"] == "available"
    assert out["erasure_fence"] is None


# -- fail closed -------------------------------------------------------------


def test_store_outage_is_unavailable_with_no_detail():
    out = _status(error=Unavailable())
    assert out["availability"] == "unavailable"
    assert out["coverage"] == [] and out["warnings"] == []
    assert set(out) == set(status_mod.STATUS_FIELDS)


def test_unexpected_error_is_unavailable_and_never_echoes_text(caplog):
    err = RuntimeError(f"10.9.9.9 password={CANARY} {OWNER} {ACCOUNT}")
    out = _status(error=err)
    assert out["availability"] == "unavailable"
    text = json.dumps(out) + caplog.text
    for secret in (CANARY, OWNER, ACCOUNT, "10.9.9.9"):
        assert secret not in text


def test_inactive_owner_is_not_configured():
    assert _status(_data(owner_active=False))["availability"] == "not_configured"


@pytest.mark.parametrize(
    "drop",
    ["PDP_PORTFOLIO_DB_HOST", "PDP_PORTFOLIO_DB_PASSWORD", "PDP_READ_API_OWNER_ID"],
)
def test_missing_setting_is_not_configured_without_connecting(drop):
    env = {k: v for k, v in ENV.items() if k != drop}

    def connect():  # pragma: no cover - must never run
        raise AssertionError("connected without settings")

    out = status_mod.read_status(env=env, connect=connect)
    assert out["availability"] == "not_configured"
    assert CANARY not in json.dumps(out)


def test_malformed_owner_id_is_not_configured():
    env = {**ENV, "PDP_READ_API_OWNER_ID": "not-a-uuid"}
    out = status_mod.read_status(env=env)
    assert out["availability"] == "not_configured"


def test_non_canonical_schema_is_refused():
    env = {**ENV, "PDP_PORTFOLIO_DB_NAME": "openbb_fmp_cache"}
    assert status_mod.read_status(env=env)["availability"] == "not_configured"


def test_unreachable_database_is_unavailable_without_detail():
    def connect():
        raise OSError(f"cannot reach 10.9.9.9 password={CANARY}")

    out = status_mod.read_status(env=ENV, connect=connect)
    assert out["availability"] == "unavailable"
    assert CANARY not in json.dumps(out) and "10.9.9.9" not in json.dumps(out)


def test_owner_env_name_is_the_read_api_binding():
    from portfolio_utils.portfolio_db.read_api import router

    assert status_mod.OWNER_ENV == router.OWNER_ENV


# -- privacy contract ---------------------------------------------------------

DROPPED_FIELDS = (
    "policy_epoch",
    "last_successful_retrieval_at",
    "last_publication_at",
    "erased_bindings",
)

FACT_KEY = re.compile(
    r"amount|price|value|units|quantity|quantities|symbol|cost|balance_|market|"
    r"account_id|account_ref|owner|label|institution|description|^id$|_id$",
    re.IGNORECASE,
)


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _keys(item)


def test_output_has_only_status_keys_and_no_identifiers():
    out = _status(_data(pending_bindings=1, erasure_tombstones=1))
    assert set(out) == set(status_mod.STATUS_FIELDS)
    assert set(DROPPED_FIELDS).isdisjoint(status_mod.STATUS_FIELDS)
    assert [k for k in _keys(out) if FACT_KEY.search(k)] == []
    text = json.dumps(out)
    assert OWNER not in text and ACCOUNT not in text


# -- SQL contract -------------------------------------------------------------


def _owner_scoped(sql: str) -> list[str]:
    missing = []
    for _table, alias in ALIAS_RE.findall(sql):
        if not re.search(rf"\b{alias}\.owner_id\s*=\s*%s", sql):
            missing.append(alias)
    return missing


def test_every_status_query_is_owner_scoped_select_and_selects_no_ids_or_values():
    assert status_mod.STATUS_QUERIES
    for name, sql in status_mod.STATUS_QUERIES.items():
        assert sql.lstrip().upper().startswith("SELECT"), name
        assert ALIAS_RE.findall(sql), name
        assert _owner_scoped(sql) == [], name
        select_list = sql.split(" FROM ", 1)[0]
        for banned in ("amount", "units", "price", "symbol", "masked_label", "secret"):
            assert banned not in select_list, (name, banned)


class _Cursor:
    def __init__(self, rows_by_marker):
        self.rows_by_marker = rows_by_marker
        self.description = None
        self._rows: list = []
        self.executed: list = []

    def execute(self, sql, args=None):
        self.executed.append((sql, args))
        for marker, (cols, rows) in self.rows_by_marker.items():
            if marker in sql:
                if isinstance(rows, Exception):
                    raise rows
                self.description = [(c,) for c in cols]
                self._rows = rows
                return
        self.description, self._rows = [], []

    def fetchall(self):
        return list(self._rows)


def test_sql_session_maps_rows_and_isolates_a_tombstone_privilege_error():
    q = status_mod.STATUS_QUERIES
    cur = _Cursor(
        {
            q["owner"]: (("status",), [("active",)]),
            q["binding"]: (("state",), [("ready",)]),
            q["consent"]: (("approved_at", "revoked_at"), [(NOW, None)]),
            q["pending_bindings"]: (("n",), [(1,)]),
            q["accounts"]: (("account_kind", "n"), [("investment", 2)]),
            q["generations"]: (
                (
                    "account_kind",
                    "resource",
                    "completeness",
                    "retrieved_at",
                    "published_at",
                    "newer_published",
                ),
                [("investment", "positions", "complete", NOW, NOW, 0)],
            ),
            q["erasure_tombstones"]: (("n",), PermissionError("1142 denied")),
        }
    )
    s = status_mod.StatusSession(cur)
    assert s.owner_active(OWNER) is True
    assert s.binding_state(OWNER, "snaptrade") == "ready"
    assert s.consent(OWNER, "snaptrade") == (NOW, None)
    assert s.pending_bindings(OWNER) == 1
    assert s.account_kinds(OWNER) == {"investment": 2}
    assert s.generations(OWNER)[0]["resource"] == "positions"
    assert s.erasure_tombstones(OWNER) is None
    for _sql, args in cur.executed:
        assert OWNER in args


def test_repository_session_factory_is_used_for_status():
    class Conn:
        def __init__(self):
            self.cur = _Cursor({})

        def cursor(self):
            return self

        def execute(self, sql, args=None):
            self.cur.execute(sql, args)

        def fetchone(self):
            return ("openbb_portfolio",)

        def rollback(self):
            pass

        def close(self):
            pass

    repo = PortfolioReadRepository(
        Conn, "openbb_portfolio", session_factory=status_mod.StatusSession
    )
    with repo.session() as s:
        assert isinstance(s, status_mod.StatusSession)

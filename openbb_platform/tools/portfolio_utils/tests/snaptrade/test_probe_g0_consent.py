"""The live probe verifies the G0 consent record, not just its format (#1711).

Offline only: the autouse FS-006 harness blocks sockets, gives a temp HOME,
dead ``DB_*`` / ``MYSQL_*`` settings and clears every ``SNAPTRADE_*`` variable.
The HTTP layer is the fake transport below the cost guard, so every refusal
asserts that it was never reached. No test reads ``.env`` or a real store.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import ast
import datetime as dt
import os
from pathlib import Path
from typing import Any

import pytest
from portfolio_utils.portfolio_db import operator_auth
from portfolio_utils.portfolio_db.connector_control import (
    APPROVABLE_RESOURCES,
    CONSENT_MAX_AGE,
    InMemoryControlRepository,
)
from portfolio_utils.portfolio_db.connector_control_mysql import (
    MySqlControlRepository,
)
from portfolio_utils.snaptrade import g0_consent, probe

from .test_probe_cli import (
    CONFIRM,
    CONSENT,
    CONSENT_ID,
    NOW_DT,
    OWNER,
    OWNER_ENV,
    FakeConsentStore,
    RoutingTransport,
    approved_store,
    g0_record,
    run,
)


def _refused(store: Any, argv: list[str] | None = None, **kw: Any) -> str:
    """Run a live probe that must be refused before any call; return output."""
    transport = RoutingTransport()
    code, out, err, _ = run(
        argv or ["--live", *CONSENT],
        stdin=CONFIRM,
        transport=transport,
        consent_store=store,
        **kw,
    )
    assert code == probe.EXIT_REFUSED
    assert transport.calls == []  # never reached the HTTP layer
    assert "no snaptrade call made" in err.lower()
    assert CONSENT_ID not in out + err  # the record id is never printed
    assert OWNER not in out + err  # nor the owner id
    assert probe.CONFIRM_PHRASE not in err  # refused before the prompt
    return out + err


def test_isolation_holds_no_snaptrade_env_and_dead_db():
    assert not [n for n in os.environ if n.upper().startswith("SNAPTRADE")]
    assert os.environ["DB_PORT"] == "1"
    assert os.environ["MYSQL_PORT"] == "1"
    assert not [n for n in os.environ if n.startswith("PDP_PORTFOLIO_DB_")]


def test_probe_and_verifier_never_load_dotenv():
    for module in (probe, g0_consent):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        names = {
            getattr(n, "module", None) or a.name
            for n in ast.walk(tree)
            if isinstance(n, (ast.Import, ast.ImportFrom))
            for a in n.names
        }
        assert not any("dotenv" in (name or "") for name in names)


# -- the four required refusals --------------------------------------------


def test_well_formed_but_unknown_id_is_refused():
    store = FakeConsentStore()  # durable, but holds no such row
    out = _refused(store)
    assert store.lookups == [(OWNER, "snaptrade", g0_consent.G0_POLICY_VERSION)]
    assert "unknown_record" in out


def test_unknown_policy_version_is_refused_before_the_lookup():
    store = FakeConsentStore({CONSENT_ID: g0_record()})
    out = _refused(store, ["--live", "--g0-consent", "g0-pdp-2099-01-01.1"])
    assert "stale_policy_version" in out
    assert store.lookups == []


def test_consent_of_another_owner_is_refused():
    other = g0_record(owner_id="00000000-0000-4000-8000-0000000000bb")
    assert "unknown_record" in _refused(FakeConsentStore({CONSENT_ID: other}))


@pytest.mark.parametrize("owner", [None, "", "   ", "bad owner!", "x" * 40])
def test_missing_or_invalid_owner_is_refused(owner):
    env = {
        **_cred_env(),
        **({} if owner is None else {"IMPORT_WIZARD_OWNER_ID": owner}),
    }
    store = approved_store()
    out = _refused(store, environ=env)
    assert "owner_unconfigured" in out
    assert store.lookups == []


# -- owner binding via operator_auth (#1719) -------------------------------

OTHER_OWNER = "00000000-0000-4000-8000-0000000000bb"


def test_owner_binding_comes_from_operator_auth():
    assert g0_consent.OWNER_ID_ENV is operator_auth.OWNER_ID_ENV
    assert not hasattr(g0_consent, "_OWNER_RE")  # the #1711 stand-in is gone


@pytest.mark.parametrize(
    "owner",
    [
        "owner-1",  # the stand-in accepted any [A-Za-z0-9._-]{1,36}
        "owner.local_1",
        OWNER.upper(),  # operator_auth's UUID pattern is lower-case only
        OWNER.replace("-", ""),
        "{" + OWNER + "}",
        OWNER[:-1],
    ],
)
def test_non_uuid_owner_is_refused_before_credentials_and_lookup(owner):
    store = approved_store()
    # no credentials in the env: an owner refusal must come first (exit 2, not 3)
    out = _refused(store, environ={"IMPORT_WIZARD_OWNER_ID": owner})
    assert "owner_unconfigured" in out
    assert owner not in out
    assert store.lookups == []


def test_mismatched_owner_is_refused_without_naming_either_owner():
    # a valid UUID, but not the owner who approved G0
    store = approved_store()
    out = _refused(
        store, environ={**_cred_env(), "IMPORT_WIZARD_OWNER_ID": OTHER_OWNER}
    )
    assert "unknown_record" in out
    assert OTHER_OWNER not in out
    assert store.lookups == [(OTHER_OWNER, "snaptrade", g0_consent.G0_POLICY_VERSION)]


def test_verifier_refuses_a_row_whose_owner_is_not_the_configured_uuid():
    class Sloppy:  # ignores the key; returns a near-miss owner spelling
        def consent_record_for(self, *_key: str) -> Any:
            return g0_record(owner_id=OWNER.upper())

    with pytest.raises(g0_consent.G0ConsentRefused) as exc:
        g0_consent.verify_g0_consent(
            Sloppy(), OWNER, g0_consent.G0_POLICY_VERSION, now=NOW_DT
        )
    assert exc.value.reason == "unknown_record"


def test_probe_reads_the_owner_through_operator_auth(monkeypatch):
    seen: list[str] = []

    def spy(environ):
        value = operator_auth.configured_owner_id(environ)
        seen.append(value)
        return value

    monkeypatch.setattr(probe, "configured_owner_id", spy)
    store = approved_store()
    transport = RoutingTransport()
    run(["--live", *CONSENT], stdin="no\n", transport=transport, consent_store=store)
    assert seen == [OWNER]
    assert store.lookups == [(OWNER, "snaptrade", g0_consent.G0_POLICY_VERSION)]


def test_declined_record_is_refused():
    # the store records a decline or withdrawal as a revocation
    revoked = g0_record(revoked_at=NOW_DT - dt.timedelta(days=1))
    out = _refused(FakeConsentStore({CONSENT_ID: revoked}))
    assert "declined_or_revoked" in out


def test_expired_record_is_refused():
    old = g0_record(approved_at=NOW_DT - CONSENT_MAX_AGE - dt.timedelta(minutes=1))
    out = _refused(FakeConsentStore({CONSENT_ID: old}))
    assert "consent_expired" in out


def test_stale_policy_version_is_refused():
    # the owner approved an older disclosure; that version is no longer current
    stale = g0_record(policy_version="g0-2025-01")
    store = FakeConsentStore({CONSENT_ID: stale})
    out = _refused(store, ["--live", "--g0-consent", "g0-2025-01"])
    assert "stale_policy_version" in out


# -- other refusals ----------------------------------------------------------


@pytest.mark.parametrize("gate_ref", [None, "G0", "G1", "G0-decline", "g0-1543"])
def test_record_for_another_gate_is_refused(gate_ref):
    other = g0_record(gate_ref=gate_ref)
    out = _refused(FakeConsentStore({CONSENT_ID: other}))
    assert "not_a_g0_approval" in out


def test_record_for_another_provider_is_refused():
    other = g0_record(provider="fidelity")

    class Sloppy:  # ignores the key: the verifier must still check the provider
        def consent_record_for(self, *_key: str) -> Any:
            return other

    assert "unknown_record" in _refused(FakeConsentStore({CONSENT_ID: other}))
    assert "not_a_g0_approval" in _refused(Sloppy())


def test_future_dated_record_is_refused():
    future = g0_record(approved_at=NOW_DT + dt.timedelta(hours=1))
    assert "consent_invalid" in _refused(FakeConsentStore({CONSENT_ID: future}))


def test_store_returning_another_owners_row_is_refused():
    class Sloppy:  # ignores the key: the verifier must still check the owner
        def consent_record_for(self, *_key: str) -> Any:
            return g0_record(owner_id="00000000-0000-4000-8000-0000000000bb")

    assert "unknown_record" in _refused(Sloppy())


def test_constants_match_the_g0_disclosure_packet():
    assert g0_consent.G0_GATE_REF == "G0-1543"
    assert g0_consent.G0_POLICY_VERSION == "g0-pdp-2026-12-18.1"


# -- resources: every resource read must be approved -----------------------


@pytest.mark.parametrize("missing", probe.CONSENT_RESOURCES)
def test_record_missing_a_read_resource_is_refused(missing):
    kept = tuple(r for r in probe.CONSENT_RESOURCES if r != missing)
    narrow = g0_record(approved_resources=kept)
    out = _refused(FakeConsentStore({CONSENT_ID: narrow}))
    assert "resource_not_approved" in out


def test_include_orders_is_refused_with_any_approvable_consent():
    # the widest consent the control plane can record still lacks orders (D6)
    widest = g0_record(approved_resources=tuple(sorted(APPROVABLE_RESOURCES)))
    store = FakeConsentStore({CONSENT_ID: widest})
    out = _refused(store, ["--live", *CONSENT, "--include-orders"])
    assert "orders_not_approvable" in out
    assert store.lookups == []  # refused outright, before the store is asked
    # the same consent passes the gate without orders
    code, _, err, _ = run(["--live", *CONSENT], stdin="no\n", consent_store=store)
    assert code == probe.EXIT_REFUSED and probe.CONFIRM_PHRASE in err


def _orders_record() -> Any:
    """Return a hand-built row listing orders (the control plane never writes one)."""
    resources = (*probe.CONSENT_RESOURCES, probe.ORDERS_RESOURCE)
    return g0_record(approved_resources=resources)


def test_include_orders_is_refused_even_if_a_row_lists_orders():
    store = FakeConsentStore({CONSENT_ID: _orders_record()})
    out = _refused(store, ["--live", *CONSENT, "--include-orders"])
    assert "orders_not_approvable" in out
    assert store.lookups == []


def test_verifier_refuses_a_required_resource_that_is_not_approvable():
    store = FakeConsentStore({CONSENT_ID: _orders_record()})
    with pytest.raises(g0_consent.G0ConsentRefused) as info:
        g0_consent.verify_g0_consent(
            store,
            OWNER,
            g0_consent.G0_POLICY_VERSION,
            now=NOW_DT,
            required_resources=(*probe.CONSENT_RESOURCES, probe.ORDERS_RESOURCE),
        )
    assert info.value.reason == "resource_not_approvable"
    assert store.lookups == []  # refused before the store is asked


def test_probe_consent_resources_are_all_approvable():
    assert set(probe.CONSENT_RESOURCES) <= APPROVABLE_RESOURCES
    assert probe.ORDERS_RESOURCE not in APPROVABLE_RESOURCES


# -- the store fails closed ------------------------------------------------


def test_in_memory_store_is_refused_even_with_a_valid_row():
    memory = InMemoryControlRepository()
    memory.record_consent(g0_record())
    assert "store_in_memory" in _refused(memory)


def test_default_store_is_in_memory_and_refused():
    # no IMPORT_WIZARD_CONTROL_STORE: the wizard default is the memory store
    assert "store_in_memory" in _refused(None)


def test_mysql_store_without_settings_is_refused_as_unreachable():
    env = {g0_consent.CONTROL_STORE_ENV: "mysql"}
    out = _refused(None, environ={**_cred_env(), **OWNER_ENV, **env})
    assert "store_unreachable" in out


def test_unreachable_store_fails_closed_without_leaking():
    class Down:
        def consent_record_for(self, owner_id: str, *_rest: str) -> Any:
            raise ConnectionError(f"cannot reach db for {owner_id} pw=hunter2")

    out = _refused(Down())
    assert "store_unreachable" in out
    assert "hunter2" not in out


def test_store_without_a_lookup_is_refused():
    assert "store_unavailable" in _refused(object())


def test_mysql_store_from_env_is_the_durable_repository():
    store = g0_consent.consent_store_from_env({g0_consent.CONTROL_STORE_ENV: "mysql"})
    assert isinstance(store, MySqlControlRepository)
    assert g0_consent.consent_store_from_env({}) is None
    assert (
        g0_consent.consent_store_from_env({g0_consent.CONTROL_STORE_ENV: "memory"})
        is None
    )


def test_mysql_store_connects_with_the_injected_environ(monkeypatch):
    # the injected env selects both the store mode and its DB target; the
    # process env holds no PDP_PORTFOLIO_DB_* (isolation), so a lookup that
    # read os.environ would fail on missing settings instead
    import pymysql  # pylint: disable=import-outside-toplevel

    seen: dict[str, Any] = {}

    def fake_connect(**kwargs: Any) -> Any:
        seen.update(kwargs)
        raise ConnectionError("stop before any I/O")

    monkeypatch.setattr(pymysql, "connect", fake_connect)
    env = {
        **_cred_env(),
        **OWNER_ENV,
        g0_consent.CONTROL_STORE_ENV: "mysql",
        "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
        "PDP_PORTFOLIO_DB_PORT": "1",
        "PDP_PORTFOLIO_DB_USER": "injected-user",
        "PDP_PORTFOLIO_DB_PASSWORD": "injected-pw",
    }
    out = _refused(None, environ=env)
    assert "store_unreachable" in out
    assert "injected-pw" not in out
    assert (seen["host"], seen["port"], seen["user"]) == (
        "127.0.0.1",
        1,
        "injected-user",
    )
    assert seen["database"] == "openbb_portfolio"


def test_consent_is_checked_before_credentials():
    # no credentials either: the consent refusal comes first (exit 2, not 3)
    _refused(FakeConsentStore(), environ=OWNER_ENV)


# -- the happy path still needs the typed phrase -----------------------------


def test_verified_record_reaches_the_typed_confirmation():
    store = approved_store()
    transport = RoutingTransport()
    code, out, err, _ = run(
        ["--live", *CONSENT], stdin="no\n", transport=transport, consent_store=store
    )
    assert store.lookups == [(OWNER, "snaptrade", g0_consent.G0_POLICY_VERSION)]
    assert probe.CONFIRM_PHRASE in err
    assert code == probe.EXIT_REFUSED
    assert transport.calls == []
    assert CONSENT_ID not in out + err


def test_record_just_inside_the_365_day_window_is_accepted():
    recent = g0_record(approved_at=NOW_DT - CONSENT_MAX_AGE + dt.timedelta(minutes=1))
    store = FakeConsentStore({CONSENT_ID: recent})
    code, out, err, transport = run(
        ["--live", *CONSENT], stdin=CONFIRM, consent_store=store
    )
    assert code == probe.EXIT_OK
    assert transport.calls  # the fake transport, below the cost guard
    assert "consent record: verified" in out
    assert CONSENT_ID not in out + err


def test_verifier_accepts_naive_utc_timestamps():
    naive = g0_record(approved_at=(NOW_DT - dt.timedelta(days=2)).replace(tzinfo=None))
    result = g0_consent.verify_g0_consent(
        FakeConsentStore({CONSENT_ID: naive}),
        OWNER,
        g0_consent.G0_POLICY_VERSION,
        now=NOW_DT,
    )
    assert result.policy_version == g0_consent.G0_POLICY_VERSION
    assert not hasattr(result, "id")


def test_malformed_id_is_refused_before_the_store_is_asked():
    store = FakeConsentStore()
    code, _, _, transport = run(
        ["--live", "--g0-consent=has space"], stdin=CONFIRM, consent_store=store
    )
    assert code == probe.EXIT_REFUSED
    assert store.lookups == []
    assert transport.calls == []


def _cred_env() -> dict[str, str]:
    from .adapter_support import (  # pylint: disable=import-outside-toplevel
        CANARY_CLIENT_ID,
        CANARY_CONSUMER_KEY,
    )

    return {
        probe.ENV_CLIENT_ID: CANARY_CLIENT_ID,
        probe.ENV_CONSUMER_KEY: CANARY_CONSUMER_KEY,
    }

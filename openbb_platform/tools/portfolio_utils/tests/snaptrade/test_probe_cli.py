"""Owner-run read-only capability probe CLI (FS-004, #1544).

Everything here is offline: the autouse FS-006 harness blocks sockets, the
transport is a fake that routes synthetic fixtures by path, and credentials
are the canary values. No test makes or could make a live SnapTrade call.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import ast
import datetime as dt
import io
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from portfolio_utils.portfolio_db.connector_control import ConsentRecord
from portfolio_utils.snaptrade import ALLOWLIST, TransportResponse, g0_consent, probe
from portfolio_utils.snaptrade.cost_guard import CostGuard

from .adapter_support import CANARY_CLIENT_ID, CANARY_CONSUMER_KEY, ok_json
from .isolation import (
    CANARY_ACCOUNT_NUMBER,
    CANARY_AMOUNT,
    CANARY_SECRETS,
    CANARY_SYMBOL,
    load_fixture,
)

# 2026-12-16T03:00:00Z: six hours after the fixtures' data_freshness.as_of.
NOW = 1797390000
CONFIRM = probe.CONFIRM_PHRASE + "\n"
CONSENT = ["--g0-consent", g0_consent.G0_POLICY_VERSION]
OWNER = "00000000-0000-4000-8000-0000000000aa"
OWNER_ENV = {g0_consent.OWNER_ID_ENV: OWNER}
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-")

ACCT = {
    n: f"00000000-0000-4000-8000-00000000010{n}" for n in range(1, 6)
}  # matches fixtures/accounts/accounts_list.json
AUTH_OK = "00000000-0000-4000-8000-000000000201"
AUTH_DISABLED = "00000000-0000-4000-8000-000000000202"


def _fx(relative: str, status: int = 200) -> TransportResponse:
    return ok_json(load_fixture(relative), status=status)


@dataclass
class RoutingTransport:
    """Fake transport answering by path (and offset); records every call."""

    overrides: Mapping[str, TransportResponse] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def send(self, method, url, headers, body, timeout):  # noqa: ARG002,PLR0911
        """Record the call and answer from the synthetic corpus."""
        parts = urlsplit(url)
        path = parts.path
        self.calls.append((method, path))
        if path in self.overrides:
            return self.overrides[path]
        if path == "/accounts":
            return _fx("accounts/accounts_list.json")
        if path == "/authorizations":
            return ok_json(
                [
                    {"id": AUTH_OK, "disabled": False},
                    {"id": AUTH_DISABLED, "disabled": True},
                ]
            )
        if path.endswith("/positions/all"):
            if ACCT[2] in path:
                return _fx("positions/positions_empty_complete.json")
            if ACCT[3] in path:
                return _fx("errors/http_403_feature_not_enabled.json", 403)
            return _fx("positions/positions_all.json")
        if path.endswith("/balances/v2"):
            return _fx("balances_v2/balances_v2.json")
        if path.endswith("/transactions"):
            if ACCT[2] in path:
                return _fx("transactions/transactions_empty_initial_sync.json")
            offset = int(parse_qs(parts.query).get("offset", ["0"])[0])
            page = {0: 1, 4: 2, 8: 3}[offset]
            return _fx(f"transactions/transactions_page_{page}.json")
        if path.endswith("/orders/all"):
            return _fx("orders/orders_all.json")
        raise AssertionError("unexpected path requested")  # pragma: no cover


class _Clock:
    def __init__(self) -> None:
        self.now = float(NOW)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _env(**extra: str) -> dict[str, str]:
    return {
        probe.ENV_CLIENT_ID: CANARY_CLIENT_ID,
        probe.ENV_CONSUMER_KEY: CANARY_CONSUMER_KEY,
        **OWNER_ENV,
        **extra,
    }


CONSENT_ID = "G0-consent-record-a"  # a record id: never asked for or printed
NOW_DT = dt.datetime.fromtimestamp(NOW, dt.timezone.utc)


def g0_record(record_id: str = CONSENT_ID, **changes: Any) -> ConsentRecord:
    """Return a synthetic G0 approval, 30 days old, for the current version."""
    fields: dict[str, Any] = {
        "id": record_id,
        "owner_id": OWNER,
        "provider": "snaptrade",
        "policy_version": g0_consent.G0_POLICY_VERSION,
        "approved_resources": ("accounts", "balances", "positions", "transactions"),
        "approved_at": NOW_DT - dt.timedelta(days=30),
        "gate_ref": g0_consent.G0_GATE_REF,
        **changes,
    }
    return ConsentRecord(**fields)


@dataclass
class FakeConsentStore:
    """Durable-store stand-in: matches rows like the SQL, records lookups."""

    records: dict[str, ConsentRecord] = field(default_factory=dict)
    lookups: list[tuple[str, str, str]] = field(default_factory=list)

    def consent_record_for(
        self, owner_id: str, provider: str, policy_version: str
    ) -> ConsentRecord | None:
        """Record the lookup and return the matching row, if any."""
        self.lookups.append((owner_id, provider, policy_version))
        return next(
            (
                r
                for r in self.records.values()
                if (r.owner_id, r.provider, r.policy_version)
                == (owner_id, provider, policy_version)
            ),
            None,
        )


def approved_store() -> FakeConsentStore:
    return FakeConsentStore({CONSENT_ID: g0_record()})


def render_with_orders() -> str:
    """Run the probe stack with orders below ``main`` and render the matrix.

    ``main`` refuses ``--include-orders`` with ``--live`` (orders cannot be
    approved, D6), so the orders column is exercised here, offline, on the
    fake transport behind the same cost guard.
    """
    clock = _Clock()
    reader = probe.build_probe_reader(
        probe.PersonalApiKey(
            client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY
        ),
        include_orders=True,
        transport=RoutingTransport(),
        clock=clock,
        sleep=clock.sleep,
    )
    result = probe.run_probe(reader, include_orders=True, max_pages=10)
    return probe.render(result, include_orders=True)


_DEFAULT_STORE: Any = object()


def run(  # pylint: disable=too-many-arguments
    argv: list[str],
    *,
    stdin: str = "",
    environ: Mapping[str, str] | None = None,
    transport: RoutingTransport | None = None,
    consent_store: Any = _DEFAULT_STORE,
) -> tuple[int, str, str, RoutingTransport]:
    transport = transport or RoutingTransport()
    extra: dict[str, Any] = {}
    if consent_store is _DEFAULT_STORE:
        extra["consent_store"] = approved_store()
    elif consent_store is not None:
        extra["consent_store"] = consent_store
    out, err = io.StringIO(), io.StringIO()
    clock = _Clock()
    code = probe.main(
        argv,
        stdin=io.StringIO(stdin),
        stdout=out,
        stderr=err,
        environ=_env() if environ is None else environ,
        transport=transport,
        clock=clock,
        sleep=clock.sleep,
        **extra,
    )
    return code, out.getvalue(), err.getvalue(), transport


def _rows(output: str) -> dict[tuple[str, str], dict[str, str]]:
    """Parse the detail table into {(account, resource): row}."""
    lines = [ln for ln in output.splitlines() if ln.startswith("| ")]
    header_idx = next(
        i for i, ln in enumerate(lines) if ln.startswith("| account | resource |")
    )
    header = [c.strip() for c in lines[header_idx].strip("|").split("|")]
    rows: dict[tuple[str, str], dict[str, str]] = {}
    for line in lines[header_idx + 2 :]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != len(header):
            break
        row = dict(zip(header, cells))
        rows[(row["account"], row["resource"])] = row
    return rows


# -- gating: nothing touches the network without --live + G0 + confirmation --


def test_default_is_dry_run_with_planned_operations_and_no_call():
    code, out, _, transport = run([], environ={})
    assert code == 0
    assert transport.calls == []
    assert "dry run" in out.lower()
    for op_id in probe.PROBE_OPERATIONS:
        assert op_id in out
    assert "get_orders_all" not in out  # orders only with --include-orders


def test_dry_run_reports_credential_presence_without_reading_it(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text("not json at all " + CANARY_CONSUMER_KEY, encoding="utf-8")
    code, out, err, _ = run(["--secret-file", str(secret)], environ={})
    assert code == 0
    assert "configured" in out
    assert CANARY_CONSUMER_KEY not in out + err


def test_live_without_g0_consent_is_refused_before_any_call():
    code, out, err, transport = run(["--live"], stdin=CONFIRM)
    assert code == probe.EXIT_REFUSED
    assert transport.calls == []
    assert "G0" in out + err


@pytest.mark.parametrize("bad", ["", "x", "has space", "a" * 80, "-starts-dash"])
def test_malformed_g0_consent_is_refused(bad):
    code, _, _, transport = run(["--live", f"--g0-consent={bad}"], stdin=CONFIRM)
    assert code == probe.EXIT_REFUSED
    assert transport.calls == []


@pytest.mark.parametrize(
    "typed", ["", "yes\n", "probe read-only\n", probe.CONFIRM_PHRASE + "x\n"]
)
def test_live_needs_exact_typed_confirmation(typed):
    code, out, err, transport = run(["--live", *CONSENT], stdin=typed)
    assert code == probe.EXIT_REFUSED
    assert transport.calls == []
    assert "no snaptrade call" in (out + err).lower()


def test_confirmation_prompt_goes_to_stderr_not_the_matrix():
    _, out, err, _ = run(["--live", *CONSENT], stdin=CONFIRM)
    assert probe.CONFIRM_PHRASE in err
    assert probe.CONFIRM_PHRASE not in out


# -- credentials: file or environment only, never an argument, never printed --


def test_no_argument_can_carry_the_key():
    options = {
        opt for action in probe.build_parser()._actions for opt in action.option_strings
    }
    assert options == {
        "-h",
        "--help",
        "--live",
        "--g0-consent",
        "--secret-file",
        "--include-orders",
        "--max-pages",
    }
    with pytest.raises(SystemExit):
        probe.build_parser().parse_args(["--consumer-key", CANARY_CONSUMER_KEY])


def test_live_without_credentials_stops_before_any_call():
    code, out, err, transport = run(
        ["--live", *CONSENT], stdin=CONFIRM, environ=OWNER_ENV
    )
    assert code == probe.EXIT_NO_CREDENTIALS
    assert transport.calls == []
    assert "not configured" in (out + err).lower()


def test_secret_file_is_used_and_never_echoed(tmp_path):
    secret = tmp_path / "snaptrade.json"
    secret.write_text(
        json.dumps(
            {"client_id": CANARY_CLIENT_ID, "consumer_key": CANARY_CONSUMER_KEY}
        ),
        encoding="utf-8",
    )
    code, out, err, transport = run(
        ["--live", *CONSENT, "--secret-file", str(secret)],
        stdin=CONFIRM,
        environ=OWNER_ENV,
    )
    assert code == 0
    assert transport.calls
    for secret_value in CANARY_SECRETS:
        assert secret_value not in out + err
    assert str(tmp_path) not in out


def test_secret_file_from_environment_variable(tmp_path):
    secret = tmp_path / "snaptrade.json"
    secret.write_text(
        json.dumps(
            {"client_id": CANARY_CLIENT_ID, "consumer_key": CANARY_CONSUMER_KEY}
        ),
        encoding="utf-8",
    )
    code, _, _, transport = run(
        ["--live", *CONSENT],
        stdin=CONFIRM,
        environ={probe.ENV_SECRET_FILE: str(secret), **OWNER_ENV},
    )
    assert code == 0
    assert transport.calls


@pytest.mark.parametrize(
    "content",
    [
        "{not json " + CANARY_CONSUMER_KEY,
        json.dumps({"client_id": CANARY_CLIENT_ID}),
        json.dumps(["list", CANARY_CONSUMER_KEY]),
        json.dumps({"client_id": "", "consumer_key": CANARY_CONSUMER_KEY}),
    ],
)
def test_bad_secret_file_fails_closed_without_leaking(tmp_path, content):
    secret = tmp_path / "snaptrade.json"
    secret.write_text(content, encoding="utf-8")
    code, out, err, transport = run(
        ["--live", *CONSENT, "--secret-file", str(secret)],
        stdin=CONFIRM,
        environ=OWNER_ENV,
    )
    assert code == probe.EXIT_NO_CREDENTIALS
    assert transport.calls == []
    assert CANARY_CONSUMER_KEY not in out + err
    assert CANARY_CLIENT_ID not in out + err


# -- the stack: allowlisted probe ops only, always behind the cost guard --


def test_reader_is_built_with_cost_guard_restricted_to_probe_ops():
    reader = probe.build_probe_reader(
        probe.PersonalApiKey(
            client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY
        ),
        include_orders=False,
        transport=RoutingTransport(),
    )
    guards = reader._client._guards  # pylint: disable=protected-access
    assert isinstance(guards[0], CostGuard)
    assert guards[0].allowed == frozenset(probe.PROBE_OPERATIONS)
    assert reader._client._capabilities == frozenset()  # no orders, no portal


def test_orders_capability_only_with_include_orders():
    reader = probe.build_probe_reader(
        probe.PersonalApiKey(
            client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY
        ),
        include_orders=True,
        transport=RoutingTransport(),
    )
    guards = reader._client._guards  # pylint: disable=protected-access
    assert "get_orders_all" in guards[0].allowed
    assert reader._client._capabilities == frozenset({"orders"})


def test_probe_ops_are_a_read_only_subset_of_the_allowlist():
    ops = set(probe.PROBE_OPERATIONS) | {probe.ORDERS_OPERATION}
    assert ops <= set(ALLOWLIST)
    assert all(ALLOWLIST[op].method == "GET" for op in ops)
    assert "create_read_only_portal_session" not in ops


def test_live_run_sends_only_probe_read_operations():
    code, _, _, transport = run(["--live", *CONSENT], stdin=CONFIRM)
    assert code == 0
    allowed = [ALLOWLIST[op] for op in probe.PROBE_OPERATIONS]
    for method, path in transport.calls:
        assert method == "GET"
        assert any(op.path_regex.match(path) for op in allowed), "non-probe op"
    assert not any(p.endswith("/orders/all") for _, p in transport.calls)


# -- the capability matrix --


def test_matrix_states_counts_and_support():
    out = render_with_orders()
    rows = _rows(out)
    a_pos = rows[("A", "positions")]
    assert (a_pos["state"], a_pos["support"], a_pos["count"]) == (
        "supported",
        "verified-supported",
        "10",
    )
    assert a_pos["freshness"] == "fresh"
    assert a_pos["age_hours"] == "6"
    assert "tax_lots=1" in a_pos["fields"]
    assert rows[("A", "options")]["count"] == "1"
    assert rows[("A", "options")]["state"] == "supported"
    assert rows[("A", "balances")]["state"] == "supported"
    assert rows[("A", "activities")]["count"] == "11"
    assert rows[("A", "activities")]["state"] == "supported"
    # 2020-01-02 -> 2026-12-16 is 83 whole months (never day-exact).
    assert rows[("A", "activities")]["history_months"] == "83"
    assert rows[("A", "orders")]["count"] == "3"
    # Empty is not proof of support (AT-05).
    b_pos = rows[("B", "positions")]
    assert (b_pos["state"], b_pos["support"]) == ("empty", "unverified")
    assert rows[("B", "options")]["support"] == "unverified"
    assert rows[("B", "activities")]["state"] == "empty"
    assert "initial_sync_incomplete" in rows[("B", "activities")]["category"]
    # 403 feature-not-enabled means unsupported; options follow positions.
    c_pos = rows[("C", "positions")]
    assert (c_pos["state"], c_pos["support"]) == ("unsupported", "unsupported")
    assert c_pos["category"] == "forbidden"
    assert rows[("C", "options")]["support"] == "unsupported"
    # Account C sits on a disabled connection: stale even on HTTP 200.
    assert rows[("C", "balances")]["freshness"] == "stale_disabled_connection"


def test_orders_are_skipped_without_include_orders():
    _, out, _, _ = run(["--live", *CONSENT], stdin=CONFIRM)
    row = _rows(out)[("A", "orders")]
    assert (row["state"], row["support"]) == ("skipped", "unverified")
    assert row["category"] == "not_requested"


def test_accounts_auth_failure_is_category_only_and_nonzero():
    transport = RoutingTransport(
        overrides={"/accounts": _fx("errors/http_401.json", 401)}
    )
    code, out, _, transport = run(
        ["--live", *CONSENT], stdin=CONFIRM, transport=transport
    )
    assert code == probe.EXIT_PROBE_FAILED
    assert "auth" in out
    assert transport.calls == [("GET", "/accounts")]  # 401 is never retried


def test_malformed_accounts_payload_is_reported_not_crashed():
    transport = RoutingTransport(overrides={"/accounts": ok_json({"oops": True})})
    code, out, _, _ = run(["--live", *CONSENT], stdin=CONFIRM, transport=transport)
    assert code == probe.EXIT_PROBE_FAILED
    assert "malformed" in out


def test_unexpected_error_prints_class_name_only(monkeypatch):
    def boom(*_a: Any, **_k: Any) -> Any:
        raise KeyError(CANARY_ACCOUNT_NUMBER + " " + CANARY_AMOUNT)

    monkeypatch.setattr(probe, "fetch_snapshot", boom)
    code, out, err, _ = run(["--live", *CONSENT], stdin=CONFIRM)
    assert code == probe.EXIT_PROBE_FAILED
    assert "KeyError" in out + err
    assert CANARY_ACCOUNT_NUMBER not in out + err
    assert CANARY_AMOUNT not in out + err


# -- paste-safety: no ids, names, values or secrets; digits only in counts --

_COUNT_TOKEN = re.compile(r"\b[a-z_]+=\d+\b")
_COUNT_COLUMNS = ("count", "age_hours", "history_months")


def _strip_counts(output: str) -> str:
    """Remove every place a count may legitimately appear."""
    kept: list[str] = []
    header: list[str] | None = None
    for line in output.splitlines():
        if line.startswith("| account |"):
            header = [c.strip() for c in line.strip("|").split("|")]
        if line.startswith("| ") and header:
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) == len(header):
                cells = [
                    "" if name in _COUNT_COLUMNS and cell.isdigit() else cell
                    for name, cell in zip(header, cells)
                ]
                line = "| " + " | ".join(cells) + " |"  # noqa: PLW2901
        line = re.sub(r"^- ([a-z_ ]+): \d+$", r"- \1:", line)  # noqa: PLW2901
        kept.append(_COUNT_TOKEN.sub("", line))
    return "\n".join(kept)


def _all_fixture_strings() -> set[str]:
    """Every identifying or financial string value in the routed fixtures."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {
                    "id",
                    "number",
                    "name",
                    "institution_account_id",
                    "brokerage_authorization",
                    "symbol",
                    "raw_symbol",
                    "description",
                    "amount",
                    "units",
                    "price",
                    "transaction_id",
                    "brokerage_order_id",
                } and (isinstance(value, str) and len(value) > 3):
                    found.add(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for rel in (
        "accounts/accounts_list.json",
        "positions/positions_all.json",
        "balances_v2/balances_v2.json",
        "transactions/transactions_page_1.json",
        "orders/orders_all.json",
    ):
        walk(
            json.loads(
                (
                    Path(probe.__file__).parents[2]
                    / "tests"
                    / "snaptrade"
                    / "fixtures"
                    / rel
                ).read_text(encoding="utf-8")
            )
        )
    return found


@pytest.fixture
def live_output(caplog):
    caplog.set_level(logging.DEBUG)
    code, out, err, _ = run(["--live", *CONSENT], stdin=CONFIRM)
    assert code == 0
    return out + "\n" + render_with_orders(), err, caplog.text


def test_matrix_has_no_digits_except_counts(live_output):
    out, _, _ = live_output
    residue = _strip_counts(out)
    assert not re.search(r"\d", residue), [
        ln for ln in residue.splitlines() if re.search(r"\d", ln)
    ]


def test_output_and_logs_carry_no_ids_names_values_or_secrets(live_output):
    out, err, logs = live_output
    everything = "\n".join((out, err, logs))
    assert not UUID_RE.search(everything)
    for canary in (
        CANARY_ACCOUNT_NUMBER,
        CANARY_SYMBOL,
        CANARY_AMOUNT,
        *CANARY_SECRETS,
    ):
        assert canary not in everything
    assert "CANARY Individual" not in everything
    assert "G0-consent-record-a" not in out  # the consent id is not echoed
    leaked = [s for s in _all_fixture_strings() if s in everything]
    assert leaked == []


def test_broker_strings_map_only_to_fixed_allowlists():
    assert probe.account_type("ROTH IRA") == "roth_ira"
    assert probe.account_type("Traditional IRA") == "traditional_ira"
    assert probe.account_type(" individual ") == "individual"
    assert probe.account_type("401k") == "workplace_plan"  # no digits rendered
    assert probe.account_type("INVESTMENT") == "investment"
    # Exact tokens only, never substrings: a name around a type is "other".
    assert probe.account_type("Jane Q Doe Rollover IRA") == "other"
    assert probe.account_type("Joint 1234") == "other"
    assert probe.account_type("a|b") == "other"
    assert probe.account_type(None) == "unknown"
    assert probe.account_status("OPEN") == "open"
    assert probe.account_status("closed") == "closed"
    assert probe.account_status("Jane Doe") == "other"
    assert probe.account_label(0) == "A"
    assert probe.account_label(25) == "Z"
    assert probe.account_label(26) == "AA"


# -- writes nothing anywhere: no DB, no files --


def test_probe_imports_no_database_or_http_library():
    tree = ast.parse(Path(probe.__file__).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(("." * node.level) + (node.module or ""))
    allowed_stdlib = {
        "__future__",
        "argparse",
        "datetime",
        "json",
        "os",
        "re",
        "string",
        "sys",
        "collections.abc",
        "dataclasses",
        "pathlib",
        "typing",
    }
    for name in modules:
        assert (
            name in allowed_stdlib
            or name.startswith(".")
            or name == "portfolio_utils.import_wizard.masking"
        ), name


def test_live_run_writes_no_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob("*"))
    run(["--live", *CONSENT], stdin=CONFIRM)
    assert set(tmp_path.rglob("*")) == before


class _Page2Fails(RoutingTransport):
    """Transactions page two always answers 500; everything else as usual."""

    def send(self, method, url, headers, body, timeout):  # noqa: D102
        parts = urlsplit(url)
        if parts.path.endswith("/transactions") and "offset=4" in parts.query:
            self.calls.append((method, parts.path))
            return ok_json({"detail": "SYNTHETIC"}, status=500)
        return super().send(method, url, headers, body, timeout)


def test_rows_seen_before_a_paging_failure_still_verify_support():
    _, out, _, _ = run(["--live", *CONSENT], stdin=CONFIRM, transport=_Page2Fails())
    row = _rows(out)[("A", "activities")]
    assert (row["state"], row["support"], row["count"]) == (
        "partial",
        "verified-supported",
        "4",
    )
    assert row["category"] == "upstream"


def test_bad_arguments_are_never_echoed(capsys):
    """A key pasted as an argument by mistake must not reach the terminal."""
    for argv in (
        ["--consumer-key", CANARY_CONSUMER_KEY],
        [CANARY_CONSUMER_KEY],
        ["--max-pages", CANARY_CONSUMER_KEY],
    ):
        with pytest.raises(SystemExit) as exc:
            probe.build_parser().parse_args(argv)
        assert exc.value.code == probe.EXIT_REFUSED
        captured = capsys.readouterr()
        assert CANARY_CONSUMER_KEY not in captured.out + captured.err
        assert "values not shown" in captured.err


NAME_CANARIES = ("Jane", "Doe", "Fidelity", "Investments", "Rollover")


def test_names_in_any_broker_string_field_never_reach_the_output(caplog):
    accounts = load_fixture("accounts/accounts_list.json")
    for account in accounts:
        for key, value in list(account.items()):
            if isinstance(value, str) and key not in {"id", "brokerage_authorization"}:
                account[key] = "Jane Q Doe Rollover IRA"
        account["institution_name"] = "Fidelity Investments"
        account["status"] = "Jane Doe"
        account["account_category"] = "Jane Doe Rollover IRA"
        account["meta"] = {"owner": "Jane Doe"}
    transport = RoutingTransport(overrides={"/accounts": ok_json(accounts)})
    caplog.set_level(logging.DEBUG)
    code, out, err, _ = run(["--live", *CONSENT], stdin=CONFIRM, transport=transport)
    assert code == 0
    everything = "\n".join((out, err, caplog.text))
    for name in NAME_CANARIES:
        assert name not in everything, name
    assert "| A | other | other | other |" in out

"""SnapTrade metrics exporter (#1647, runbook G-4): offline tests, synthetic data only.

The exporter must emit only allowlisted label keys with closed-enum values,
refuse any other key and any value shaped like an account id, symbol, amount
or email, read only the health file and the connector status (never facts),
and bind to loopback only.
"""

# ruff: noqa: D101, D102, D103, D105, S101, S104

from __future__ import annotations

import ast
import json
import os
import re
import socket
import socketserver
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    metrics_exporter as mx,
)

OWNER = "00000000-0000-4000-8000-00000000000a"
BIND = "bind-canary-1"
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
MODULE = Path(mx.__file__).resolve()
RUNBOOK = (
    Path(__file__).resolve().parents[5]
    / "docs"
    / "operations"
    / "portfolio-data-platform-runbook.md"
)

# Synthetic canaries: none of these may ever appear in the exposition.
CANARY_ACCOUNT = "Z98765432"
CANARY_SYMBOL = "ZZZQ"
CANARY_EMAIL = "owner@example.invalid"
CANARY_AMOUNT = "12345.67"

_SAMPLE = re.compile(r"^([a-z_][a-z0-9_]*)(?:\{(.*)\})? (\S+)$")
_PAIR = re.compile(r'([a-z_][a-z0-9_]*)="([^"]*)"')


def health_doc(**overrides) -> dict:
    doc = {
        "state": "idle",
        "reason": None,
        "updated_at": (T0 - timedelta(seconds=30)).isoformat(),
        "next_run_at": (T0 + timedelta(hours=2)).isoformat(),
        "last_run_at": (T0 - timedelta(hours=1)).isoformat(),
        "last_outcome": "complete",
        "last_success_at": (T0 - timedelta(hours=1)).isoformat(),
        "counters": {
            "accounts_in_scope": 2,
            "pages": 7,
            "resources_complete": 3,
            "resources_incomplete": 0,
            "no_change": 1,
        },
        "freshness": "fresh",
        "window": "incremental",
        "failures": 0,
        "retry_at": None,
        "last_status_at": (T0 - timedelta(minutes=5)).isoformat(),
        "known_gaps": 0,
        "state_persisted": True,
        "state_issue": None,
    }
    doc.update(overrides)
    return doc


def write_health(tmp_path: Path, doc: dict) -> Path:
    path = tmp_path / "health.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def control_world(state: str = "ready") -> cc.InMemoryControlRepository:
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", state), "secret-ref-canary")
    repo.record_consent(
        cc.ConsentRecord("c-1", OWNER, "snaptrade", "v1", ("positions",), T0)
    )
    repo.epochs.append((OWNER, 4, "consent", T0))
    return repo


def parse(text: str) -> list[tuple[str, dict[str, str], str]]:
    rows = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE.match(line)
        assert match, f"not a Prometheus sample line: {line!r}"
        labels = dict(_PAIR.findall(match.group(2) or ""))
        rows.append((match.group(1), labels, match.group(3)))
    return rows


def full_exposition(tmp_path: Path, doc: dict | None = None, state="paused") -> str:
    path = write_health(tmp_path, doc or health_doc())
    repo = control_world(state)
    reader = mx.control_status_reader(OWNER, repo_factory=lambda: repo)
    return mx.collect(path, reader, now=T0).render()


# -- forbidden labels are refused ---------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "account_id",
        "account",
        "account_name",
        "symbol",
        "ticker",
        "cusip",
        "amount",
        "balance",
        "market_value",
        "quantity",
        "email",
        "owner_id",
        "binding_id",
        "secret_ref",
        "url",
        "path",
    ],
)
def test_forbidden_label_keys_are_refused(key):
    with pytest.raises(mx.LabelRefused) as err:
        mx.check_label(key, "ready")
    assert err.value.code == "label_key_not_allowed"
    metrics = mx.MetricSet()
    with pytest.raises(mx.LabelRefused) as err:
        metrics.add("snaptrade_worker_failures", 1, **{key: "ready"})
    assert err.value.code == "label_key_not_allowed"


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        (CANARY_ACCOUNT, "account_id"),
        ("x1234", "account_id"),
        ("acct_00012345", "account_id"),
        (CANARY_SYMBOL, "symbol"),
        ("AAPL", "symbol"),
        ("BRK.B", "symbol"),
        (CANARY_AMOUNT, "amount"),
        ("$100", "amount"),
        ("1,000.50", "amount"),
        ("-42", "amount"),
        (CANARY_EMAIL, "email"),
        ("owner_at_example@x", "email"),
        ("00000000-0000-4000-8000-00000000000a", "hex_id"),
        ("deadbeefcafe", "hex_id"),
        ("https_api_example", None),  # a code shape but not in any enum
        ("/home/someone", "path_or_url"),
        ("free text", "whitespace"),
    ],
)
def test_sensitive_label_values_are_refused_for_every_key(value, rule):
    for key in mx.LABEL_ALLOWLIST:
        with pytest.raises(mx.LabelRefused) as err:
            mx.check_label(key, value)
        expected = (
            "label_value_not_allowed" if rule is None else "label_value_sensitive"
        )
        assert err.value.code == expected
        # The refusal never echoes the value.
        assert value not in str(err.value)


def test_symbol_like_lowercase_code_outside_enum_is_refused():
    # A lowercase ticker passes the shape check, so the closed enum must stop it.
    with pytest.raises(mx.LabelRefused) as err:
        mx.check_label("reason", "aapl")
    assert err.value.code == "label_value_not_allowed"


def test_every_enum_member_passes_its_own_check():
    for key, allowed in mx.LABEL_ALLOWLIST.items():
        for value in allowed:
            assert mx.check_label(key, value) == value


def test_undeclared_label_for_a_metric_is_refused():
    metrics = mx.MetricSet()
    with pytest.raises(mx.LabelRefused) as err:
        metrics.add("snaptrade_worker_failures", 1, state="idle")
    assert err.value.code == "label_keys_mismatch"
    with pytest.raises(ValueError, match="unknown metric"):
        metrics.add("snaptrade_account_balance", 1)


def test_collector_maps_unknown_codes_to_other(tmp_path):
    doc = health_doc(
        state=CANARY_SYMBOL,
        reason=CANARY_ACCOUNT,
        last_outcome=CANARY_EMAIL,
        freshness=CANARY_AMOUNT,
        window="aapl",
        counters={"pages": 1, CANARY_SYMBOL.lower(): 5, "acct_12345678": 9},
    )
    text = full_exposition(tmp_path, doc)
    rows = parse(text)
    assert ("snaptrade_worker_reason", {"reason": "other"}, "1") in rows
    assert ("snaptrade_worker_last_outcome", {"outcome": "other"}, "1") in rows
    assert ("snaptrade_worker_window", {"window": "other"}, "1") in rows
    assert ("snaptrade_worker_state", {"state": "other"}, "1") in rows
    counters = {
        labels["counter"] for name, labels, _ in rows if name.endswith("run_counter")
    }
    assert counters == {"pages"}

    # Control status: unknown reason and state codes are also mapped to other.
    def unknown_codes():
        return {
            "provider": "snaptrade",
            "configured": True,
            "blocked": True,
            "blocked_reason": "new_code",
            "connection_state": "new_state",
        }

    rows = parse(mx.collect(None, unknown_codes, now=T0).render())
    assert (
        "snaptrade_connector_blocked_reason",
        {"provider": "snaptrade", "blocked_reason": "other"},
        "1",
    ) in rows
    assert (
        "snaptrade_connector_connection_state",
        {"provider": "snaptrade", "connection_state": "other"},
        "1",
    ) in rows


# -- output contains only allowlisted labels -------------------------------------


@pytest.mark.parametrize("state", ["ready", "paused", "disconnected"])
def test_output_has_only_allowlisted_labels_and_no_canaries(tmp_path, state):
    doc = health_doc(reason="credential_locked", state="blocked")
    text = full_exposition(tmp_path, doc, state)
    rows = parse(text)
    assert rows, "empty exposition from a populated health file and status"
    for name, labels, value in rows:
        assert name in mx.METRICS
        assert set(labels) == set(mx.METRICS[name].labels)
        for key, val in labels.items():
            assert key in mx.LABEL_ALLOWLIST
            assert val in mx.LABEL_ALLOWLIST[key]
        float(value)
    for canary in (OWNER, BIND, "secret-ref-canary", CANARY_ACCOUNT, CANARY_EMAIL):
        assert canary not in text
    names = {name for name, _, _ in rows}
    assert "snaptrade_connector_policy_epoch" in names
    assert "snaptrade_worker_health_age_seconds" in names


def test_paused_connector_reports_blocked_reason(tmp_path):
    rows = parse(full_exposition(tmp_path, state="paused"))
    assert ("snaptrade_connector_blocked", {"provider": "snaptrade"}, "1") in rows
    assert (
        "snaptrade_connector_blocked_reason",
        {"provider": "snaptrade", "blocked_reason": "paused"},
        "1",
    ) in rows
    assert (
        "snaptrade_connector_connection_state",
        {"provider": "snaptrade", "connection_state": "paused"},
        "1",
    ) in rows
    assert ("snaptrade_connector_policy_epoch", {"provider": "snaptrade"}, "4") in rows


def test_health_values_round_trip(tmp_path):
    rows = parse(full_exposition(tmp_path, state="ready"))
    assert ("snaptrade_worker_state", {"state": "idle"}, "1") in rows
    assert ("snaptrade_worker_state", {"state": "running"}, "0") in rows
    assert ("snaptrade_worker_run_counter", {"counter": "pages"}, "7") in rows
    assert ("snaptrade_worker_health_age_seconds", {}, "30") in rows
    assert ("snaptrade_worker_next_run_in_seconds", {}, "7200") in rows
    assert ("snaptrade_exporter_source_up", {"source": "health_file"}, "1") in rows
    assert ("snaptrade_exporter_source_up", {"source": "control_status"}, "1") in rows


def test_missing_or_oversized_health_file_is_source_down(tmp_path):
    rows = parse(mx.collect(tmp_path / "absent.json", now=T0).render())
    assert rows == [("snaptrade_exporter_source_up", {"source": "health_file"}, "0")]
    big = tmp_path / "big.json"
    big.write_text(" " * (mx.MAX_HEALTH_BYTES + 1), encoding="utf-8")
    rows = parse(mx.collect(big, now=T0).render())
    assert rows == [("snaptrade_exporter_source_up", {"source": "health_file"}, "0")]


def test_control_failure_is_source_down_and_logs_class_only(tmp_path, caplog):
    def boom():
        raise RuntimeError(f"server said {CANARY_ACCOUNT}")

    with caplog.at_level("WARNING", logger=mx.LOG.name):
        text = mx.collect(None, boom, now=T0).render()
    assert parse(text) == [
        ("snaptrade_exporter_source_up", {"source": "control_status"}, "0")
    ]
    assert CANARY_ACCOUNT not in caplog.text
    assert "RuntimeError" in caplog.text


# -- sources: status and health only, never facts ------------------------------------


class RecordingRepo:
    """Delegates to the in-memory repo and records every method called."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[str] = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if callable(attr):

            def wrapped(*args, **kwargs):
                self.calls.append(name)
                return attr(*args, **kwargs)

            return wrapped
        return attr


def test_control_source_only_reads_gate_and_binding():
    repo = RecordingRepo(control_world())
    reader = mx.control_status_reader(OWNER, repo_factory=lambda: repo)
    mx.collect(None, reader, now=T0)
    assert repo.calls
    assert set(repo.calls) <= {"gate_snapshot", "binding"}
    assert "commit_change" not in repo.calls


def test_module_imports_no_fact_reader_or_adapter():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
    # ``.freshness`` is pure (no I/O): the shared vocabulary (#1691).
    allowed_local = {".connector_control", ".connector_control_mysql", ".freshness"}
    local = {name for name in imported if name.startswith(".")}
    assert local == allowed_local
    for name in imported:
        assert "snaptrade" not in name
        assert "read_api" not in name and "publish" not in name
        assert name.split(".")[0] not in {"requests", "httpx", "pymysql", "mysql"}
    strings = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert not any(re.search(r"\bSELECT\b", s, re.IGNORECASE) for s in strings)


def test_health_fields_match_worker_allowlist():
    from portfolio_utils.snaptrade import worker  # noqa: PLC0415

    read = {
        "state",
        "reason",
        "updated_at",
        "next_run_at",
        "last_run_at",
        "last_outcome",
        "last_success_at",
        "counters",
        "freshness",
        "window",
        "failures",
        "retry_at",
        "last_status_at",
        "known_gaps",
        "state_persisted",
    }
    src = MODULE.read_text(encoding="utf-8")
    for field in read:
        assert f'"{field}"' in src
    assert read <= set(worker.HEALTH_FIELDS)
    assert set(mx.WINDOWS) - {mx.OTHER} == set(worker.WINDOW_CHOICES)


def test_label_keys_are_documented_in_the_runbook():
    text = RUNBOOK.read_text(encoding="utf-8")
    section = text.split("## 7. Allowed and forbidden operational metrics", 1)[1]
    section = section.split("\n## 8.", 1)[0]
    for key in mx.LABEL_ALLOWLIST:
        assert f"`{key}`" in section, key


# -- loopback only ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost", "LOCALHOST"]
)
def test_loopback_addresses_are_accepted(host):
    assert mx.check_loopback(host) in {"127.0.0.1", "127.0.0.2", "::1"}


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "::",
        "",
        "10.0.0.4",
        "192.168.1.10",
        "8.8.8.8",
        "example.com",
        "localhost.example.com",
        "127.0.0.1.nip.io",
        "::ffff:10.0.0.4",
    ],
)
def test_non_loopback_binds_are_refused(host):
    with pytest.raises(mx.ExporterRefused) as err:
        mx.check_loopback(host)
    assert err.value.code == "bind_not_loopback"
    with pytest.raises(mx.ExporterRefused):
        mx.LoopbackMetricsServer(host, 0, lambda: "")


def test_main_refuses_non_loopback_before_binding(monkeypatch):
    def no_bind(*args, **kwargs):
        raise AssertionError("socket bound for a refused host")

    monkeypatch.setattr(mx.LoopbackMetricsServer, "__init__", no_bind)
    out: list[str] = []
    code = mx.main(
        ["--host", "0.0.0.0", "--no-health"], environ={}, out=out.append, serve=False
    )
    assert code == 2
    assert json.loads(out[0]) == {"refused": "bind_not_loopback"}


@pytest.mark.parametrize("port", [-1, 80, 70000])
def test_bad_ports_are_refused(port):
    out: list[str] = []
    assert (
        mx.main(["--port", str(port), "--no-health"], environ={}, out=out.append) == 2
    )
    assert json.loads(out[0]) == {"refused": "port_invalid"}


def http_get(server, path: str) -> tuple[int, dict[str, str], str]:
    """Drive the real handler over a socketpair (outbound sockets are blocked)."""
    ours, theirs = socket.socketpair()
    try:
        theirs.sendall(f"GET {path} HTTP/1.0\r\nHost: x\r\n\r\n".encode())
        server.finish_request(ours, ("127.0.0.1", 1))
        server.shutdown_request(ours)
        chunks = []
        while chunk := theirs.recv(65536):
            chunks.append(chunk)
    finally:
        theirs.close()
    head, _, body = b"".join(chunks).decode("utf-8").partition("\r\n\r\n")
    lines = head.split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    return int(lines[0].split()[1]), headers, body


def test_server_serves_metrics_on_loopback_only(tmp_path):
    path = write_health(tmp_path, health_doc())
    server = mx.LoopbackMetricsServer(
        "127.0.0.1", 0, lambda: mx.collect(path, now=T0).render()
    )
    try:
        assert server.server_address[0] == "127.0.0.1"
        code, headers, body = http_get(server, "/metrics")
        assert code == 200
        assert headers["Content-Type"].startswith("text/plain; version=0.0.4")
        assert ("snaptrade_worker_state", {"state": "idle"}, "1") in parse(body)
        code, _, body = http_get(server, "/health.json")
        assert code == 404 and "idle" not in body
    finally:
        server.server_close()


def test_server_socket_is_not_reachable_on_other_interfaces():
    server = mx.LoopbackMetricsServer("127.0.0.1", 0, lambda: "")
    try:
        sock_host = server.socket.getsockname()[0]
        assert sock_host == "127.0.0.1"
        assert server.socket.family == socket.AF_INET
    finally:
        server.server_close()


# -- CLI ---------------------------------------------------------------------------------


def test_once_prints_exposition(tmp_path):
    path = write_health(tmp_path, health_doc())
    out: list[str] = []
    code = mx.main(["--once", "--health-file", str(path)], environ={}, out=out.append)
    assert code == 0
    assert parse(out[0])


def test_once_reads_state_dir_env(tmp_path):
    write_health(tmp_path, health_doc())
    out: list[str] = []
    code = mx.main(
        ["--once"], environ={mx.STATE_DIR_ENV: str(tmp_path)}, out=out.append
    )
    assert code == 0
    assert ("snaptrade_exporter_source_up", {"source": "health_file"}, "1") in parse(
        out[0]
    )


def test_control_requires_configured_owner():
    out: list[str] = []
    code = mx.main(["--once", "--no-health", "--control"], environ={}, out=out.append)
    assert code == 2
    assert json.loads(out[0]) == {"refused": "owner_unconfigured"}


def test_control_once_with_injected_repo():
    repo = control_world("ready")
    out: list[str] = []
    code = mx.main(
        ["--once", "--no-health", "--control"],
        environ={mx.OWNER_ID_ENV: OWNER},
        repo_factory=lambda: repo,
        out=out.append,
    )
    assert code == 0
    rows = parse(out[0])
    assert ("snaptrade_connector_blocked", {"provider": "snaptrade"}, "0") in rows
    assert OWNER not in out[0]


def test_control_is_refused_in_serve_mode(monkeypatch):
    def no_bind(*args, **kwargs):
        raise AssertionError("socket bound for a refused control serve")

    monkeypatch.setattr(mx.LoopbackMetricsServer, "__init__", no_bind)
    out: list[str] = []
    code = mx.main(
        ["--no-health", "--control"],
        environ={mx.OWNER_ID_ENV: OWNER},
        repo_factory=control_world,
        out=out.append,
        serve=False,
    )
    assert code == 2
    assert json.loads(out[0]) == {"refused": "control_requires_once"}


# -- integer fields are bounded ------------------------------------------------------


def test_int_fields_are_clamped_and_bad_numbers_are_absent(tmp_path):
    doc = health_doc(
        counters={
            "pages": 10**400,  # cannot become a float: absent
            "accounts_in_scope": -5,  # clamped to 0
            "resources_complete": 2**60,  # clamped to 2**53
            "no_change": float("inf"),  # non-finite: absent
            "resources_incomplete": 3,
        },
        failures=float("nan"),
        known_gaps=2**60,
    )
    path = write_health(tmp_path, doc)
    rows = parse(mx.collect(path, now=T0).render())
    counters = {
        labels["counter"]: value
        for name, labels, value in rows
        if name == "snaptrade_worker_run_counter"
    }
    assert counters == {
        "accounts_in_scope": "0",
        "resources_complete": str(2**53),
        "resources_incomplete": "3",
    }
    assert ("snaptrade_worker_known_gaps", {}, str(2**53)) in rows
    assert "snaptrade_worker_failures" not in {name for name, _, _ in rows}
    assert ("snaptrade_exporter_source_up", {"source": "health_file"}, "1") in rows


def test_policy_epoch_is_clamped():
    def huge_epoch():
        return {"provider": "snaptrade", "policy_epoch": 10**30}

    rows = parse(mx.collect(None, huge_epoch, now=T0).render())
    assert (
        "snaptrade_connector_policy_epoch",
        {"provider": "snaptrade"},
        str(2**53),
    ) in rows


# -- health file: regular files only ---------------------------------------------------


def test_non_regular_health_file_is_not_read(tmp_path, monkeypatch):
    path = write_health(tmp_path, health_doc())
    assert mx.read_health(path) is not None
    real_fstat = os.fstat

    def fifo_fstat(fd):
        st = real_fstat(fd)
        return os.stat_result((stat.S_IFIFO | 0o600, *tuple(st)[1:]))

    monkeypatch.setattr(mx.os, "fstat", fifo_fstat)
    assert mx.read_health(path) is None
    rows = parse(mx.collect(path, now=T0).render())
    assert rows == [("snaptrade_exporter_source_up", {"source": "health_file"}, "0")]


def test_directory_as_health_file_is_source_down(tmp_path):
    rows = parse(mx.collect(tmp_path, now=T0).render())
    assert rows == [("snaptrade_exporter_source_up", {"source": "health_file"}, "0")]


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW (Windows)")
def test_symlinked_health_file_is_not_followed(tmp_path):
    real = write_health(tmp_path, health_doc())
    link = tmp_path / "link.json"
    link.symlink_to(real)
    assert mx.read_health(link) is None


# -- bounded serving -------------------------------------------------------------------


def test_server_is_single_threaded_and_does_not_reuse_address():
    server = mx.LoopbackMetricsServer("127.0.0.1", 0, lambda: "")
    try:
        assert not isinstance(server, socketserver.ThreadingMixIn)
        assert server.allow_reuse_address is False
        opt = server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
        assert opt == 0
        assert server.RequestHandlerClass.timeout == mx.REQUEST_TIMEOUT_SECONDS
    finally:
        server.server_close()


def _drive(server, ours):
    server.finish_request(ours, ("127.0.0.1", 1))
    server.shutdown_request(ours)


@pytest.mark.parametrize("partial", [b"", b"GET /metr", b"GET /metrics HTTP/1.0\r\n"])
def test_stalled_client_is_dropped_after_the_timeout(partial):
    calls: list[int] = []
    server = mx.LoopbackMetricsServer(
        "127.0.0.1", 0, lambda: calls.append(1) or "", timeout=0.3
    )
    ours, theirs = socket.socketpair()
    try:
        if partial:
            theirs.sendall(partial)
        start = time.monotonic()
        worker = threading.Thread(target=_drive, args=(server, ours), daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), "stalled client held the server"
        assert time.monotonic() - start < 2
        theirs.settimeout(1)
        assert theirs.recv(65536) == b""  # dropped without a response
        assert not calls
    finally:
        theirs.close()
        server.server_close()


def test_trickling_client_is_dropped_at_the_request_deadline():
    server = mx.LoopbackMetricsServer("127.0.0.1", 0, lambda: "", timeout=0.5)
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def trickle():
        try:
            while not stop.is_set():
                theirs.sendall(b"X")  # every byte arrives well inside the timeout
                time.sleep(0.05)
        except OSError:
            pass

    sender = threading.Thread(target=trickle, daemon=True)
    try:
        sender.start()
        start = time.monotonic()
        worker = threading.Thread(target=_drive, args=(server, ours), daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive(), "trickling client held the server"
        assert time.monotonic() - start < 2
    finally:
        stop.set()
        sender.join(2)
        theirs.close()
        server.server_close()


def test_concurrent_scrapes_never_collect_concurrently(tmp_path):
    active = 0
    peak = 0
    reads = 0
    guard = threading.Lock()
    repo = control_world("ready")

    def counting_factory():
        nonlocal active, peak, reads
        with guard:
            active += 1
            reads += 1
            peak = max(peak, active)
        time.sleep(0.05)  # hold the "control connection" open
        with guard:
            active -= 1
        return repo

    reader = mx.control_status_reader(OWNER, repo_factory=counting_factory)
    server = mx.LoopbackMetricsServer(
        "127.0.0.1", 0, lambda: mx.collect(None, reader, now=T0).render()
    )
    results: list[int] = []

    def scrape():
        results.append(http_get(server, "/metrics")[0])

    try:
        threads = [threading.Thread(target=scrape) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert results == [200] * 6
        assert reads == 6
        assert peak == 1
    finally:
        server.server_close()


def test_request_error_logs_class_only(caplog, capsys):
    server = mx.LoopbackMetricsServer("127.0.0.1", 0, lambda: "")
    try:
        with caplog.at_level("WARNING", logger=mx.LOG.name):
            try:
                raise RuntimeError(f"boom {CANARY_ACCOUNT}")
            except RuntimeError:
                server.handle_error(None, ("127.0.0.9", 54321))
    finally:
        server.server_close()
    messages = [r.getMessage() for r in caplog.records if r.name == mx.LOG.name]
    assert messages == ["metrics exporter: request failed (RuntimeError)"]
    assert all(not r.exc_info for r in caplog.records)
    captured = capsys.readouterr()
    for text in (caplog.text, captured.err, captured.out):
        assert "127.0.0.9" not in text and "54321" not in text
        assert CANARY_ACCOUNT not in text and "Traceback" not in text

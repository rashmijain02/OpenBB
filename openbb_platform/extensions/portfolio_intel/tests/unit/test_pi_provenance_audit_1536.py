"""The read-only provenance audit script (#1536), against a stub server.

``scripts/pi_provenance_audit.py`` calls the 23 advisor widgets through the
gateway and records each response's data state. These tests run it against a
loopback stub HTTP server (headers, body-only provenance, an HTTP error, a
missing widget) and against the real widget backend app in the production
posture (``PI_DEMO_MODE=off``, no demo account), which must report 0 demo.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

_REPO = Path(__file__).resolve().parents[5]
_SPEC = importlib.util.spec_from_file_location(
    "pi_provenance_audit", _REPO / "scripts" / "pi_provenance_audit.py"
)
assert _SPEC and _SPEC.loader
audit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit)

TOKEN = "TOKEN-SENTINEL-7f3e"  # noqa: S105  # nosec B105 - synthetic
VALUE = "VALUE-SENTINEL-55.5"
SECRET_SCOPE = "OWNER-SENTINEL"  # noqa: S105  # nosec B105 - synthetic


def _catalogue() -> dict[str, Any]:
    widgets = {
        wid: {
            "endpoint": f"pi/{wid}",
            "params": [
                {"paramName": "account_id", "value": "demo"},
                {"paramName": "owner", "value": ""},
                {"paramName": "symbol", "value": "AAPL"},
            ],
        }
        for wid in audit.ADVISOR_WIDGETS
    }
    del widgets["pi_peer_multiples"]  # a renamed/dropped widget
    return widgets


class _Handler(BaseHTTPRequestHandler):
    seen: list[dict[str, Any]] = []

    def log_message(self, *_args: Any) -> None:  # silence the stub
        return

    def _send(self, status: int, body: Any, headers: dict[str, str]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        url = urlparse(self.path)
        self.seen.append(
            {
                "path": url.path,
                "query": parse_qs(url.query),
                "auth": self.headers.get("Authorization"),
                "method": self.command,
            }
        )
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"detail": "unauthorized"}, {})
            return
        if url.path == "/intel/widgets.json":
            self._send(200, _catalogue(), {})
            return
        wid = url.path.rsplit("/", 1)[-1]
        if wid == "pi_xray_sector":  # chart: provenance in layout.meta only
            meta = {"state": "unavailable", "source": "none", "asOf": "unknown"}
            meta["reason"] = "no account is selected"
            self._send(
                200, {"data": [{"values": [VALUE]}], "layout": {"meta": meta}}, {}
            )
        elif wid == "pi_risk_dashboard":  # metric: trailing Data State card
            cards = [{"label": "Vol", "value": VALUE}]
            cards.append({"label": "Data State", "value": "Stale: old snapshot"})
            self._send(200, cards, {})
        elif wid == "pi_equity_profile_header":  # markdown disclosure
            text = (
                f"**Price** {VALUE}\n\n---\n\n**Data state:** Cached - persisted "
                "provider responses. Source: `fmp_cached`; as of unknown."
            )
            self._send(200, text, {})
        elif wid == "pi_alerts_panel":
            self._send(403, {"detail": "account scope not authorized"}, {})
        elif wid == "pi_charting":
            self._send(
                200,
                [{"close": VALUE, "data_state": "demo"}],
                {
                    "X-PI-Data-State": "demo",
                    "X-PI-Data-Source": "stub",
                    "X-PI-Data-As-Of": "unknown",
                },
            )
        else:
            self._send(
                200,
                [{"value": VALUE, "data_state": "live"}],
                {
                    "X-PI-Data-State": "live",
                    "X-PI-Data-Source": "fmp_cached",
                    "X-PI-Data-As-Of": "2026-12-01",
                },
            )


@pytest.fixture
def stub_server() -> Iterator[str]:
    """Serve the stub gateway on a loopback port for one test."""
    _Handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/intel"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _token_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "generated.env"
    path.write_text(text, encoding="utf-8")
    return path


def test_audit_records_each_widget_and_prints_counts_only(
    stub_server: str, tmp_path: Path, capsys
) -> None:
    """Headers, body-only provenance, errors and gaps are all recorded."""
    token_file = _token_file(tmp_path, f"OTHER=x\nPI_WIDGET_BACKEND_TOKEN={TOKEN}\n")
    out = tmp_path / "report" / "audit.json"
    code = audit.main(
        [
            "--token-file",
            str(token_file),
            "--out",
            str(out),
            "--base-url",
            stub_server,
            "--allow-http",
            "--owner",
            SECRET_SCOPE,
        ]
    )
    assert code == 1  # pi_charting answered demo
    rows = {r["widget_id"]: r for r in json.loads(out.read_text(encoding="utf-8"))}
    assert list(rows) == list(audit.ADVISOR_WIDGETS)
    assert rows["pi_xray_sector"]["data_state"] == "unavailable"
    assert rows["pi_xray_sector"]["provenance_from"] == "body"
    assert rows["pi_xray_sector"]["reason"] == "no account is selected"
    assert rows["pi_risk_dashboard"]["data_state"] == "stale"
    assert rows["pi_equity_profile_header"]["data_source"] == "fmp_cached"
    assert rows["pi_equity_profile_header"]["data_state"] == "cached"
    assert rows["pi_alerts_panel"]["http_status"] == 403
    assert rows["pi_alerts_panel"]["data_state"] == "error"
    assert rows["pi_peer_multiples"]["data_state"] == "missing"
    assert rows["pi_charting"]["data_state"] == "demo"
    assert rows["pi_news_ribbon"]["data_as_of"] == "2026-12-01"
    assert rows["pi_news_ribbon"]["provenance_from"] == "headers"
    # stdout: counts by state only; no token, values or scope identifiers
    printed = capsys.readouterr()
    text = printed.out + printed.err
    assert "widgets audited: 23" in text
    assert "  demo: 1" in text and "  live: " in text
    report = out.read_text(encoding="utf-8")
    for sentinel in (TOKEN, VALUE, SECRET_SCOPE):
        assert sentinel not in text
        assert sentinel not in report
    # GET only, bearer token on every call, default params from widgets.json
    assert {c["method"] for c in _Handler.seen} == {"GET"}
    assert {c["auth"] for c in _Handler.seen} == {f"Bearer {TOKEN}"}
    first = next(c for c in _Handler.seen if c["path"].endswith("pi_xray_sector"))
    assert first["query"]["account_id"] == ["demo"]
    assert first["query"]["symbol"] == ["AAPL"]
    assert first["query"]["owner"] == [SECRET_SCOPE]  # header scope, when given


def test_audit_writes_csv(stub_server: str, tmp_path: Path) -> None:
    """A ``.csv`` output path gets one row per widget with the same fields."""
    out = tmp_path / "audit.csv"
    audit.main(
        [
            "--token-file",
            str(_token_file(tmp_path, TOKEN + "\n")),
            "--out",
            str(out),
            "--base-url",
            stub_server,
            "--allow-http",
        ]
    )
    with out.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 23
    assert set(rows[0]) == set(audit.FIELDS)
    first = next(c for c in _Handler.seen if c["path"].endswith("pi_xray_sector"))
    assert "owner" not in first["query"]  # empty header scope is not sent


def test_audit_refuses_a_bad_token_file(tmp_path: Path, capsys) -> None:
    """A missing or empty token file is a setup error, and says nothing secret."""
    assert audit.main(["--token-file", str(tmp_path / "nope"), "--out", "x"]) == 2
    empty = _token_file(tmp_path, "OTHER=1\n")
    assert audit.main(["--token-file", str(empty), "--out", "x"]) == 2
    assert "no token" in capsys.readouterr().err


def test_production_posture_reports_zero_demo(monkeypatch, tmp_path: Path) -> None:
    """Against the real backend app, demo off: the audit counts 0 ``demo``."""
    from fastapi.testclient import TestClient
    from openbb_portfolio_intel.providers.retrofit import _TIER_CALLS
    from openbb_portfolio_intel.widget_backend import widgets_endpoints
    from openbb_portfolio_intel.widget_backend.main import app

    monkeypatch.setenv("PI_DEMO_MODE", "off")
    monkeypatch.delenv("PI_ALLOW_DEMO_ACCOUNT", raising=False)
    monkeypatch.setenv("PI_PAPER_ENGINE", "sqlite")
    monkeypatch.setenv("PI_PAPER_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("PI_SNAPSHOT_ENGINE", "sqlite")
    monkeypatch.setenv("PI_SNAPSHOT_DB", str(tmp_path / "snapshots.db"))
    monkeypatch.setattr(widgets_endpoints, "_SNAPSHOT_STORE_CACHE", None)
    saved = dict(_TIER_CALLS)
    _TIER_CALLS.clear()
    client = TestClient(app, raise_server_exceptions=False)

    def fetch(url: str, params: dict[str, str]) -> tuple[int, dict, bytes]:
        response = client.get(url.removeprefix("http://intel"), params=params)
        return response.status_code, dict(response.headers), response.content

    try:
        counts = audit.run("http://intel", fetch, tmp_path / "audit.json")
    finally:
        _TIER_CALLS.clear()
        _TIER_CALLS.update(saved)
    assert sum(counts.values()) == 23
    assert counts.get("demo", 0) == 0, counts
    assert not {"missing", "error", "no-provenance"} & set(counts), counts


class _Recorder(BaseHTTPRequestHandler):
    """A server that records every request it receives (never answers 200)."""

    hits: list[dict[str, Any]] = []

    def log_message(self, *_args: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.hits.append({"path": self.path, "auth": self.headers.get("Authorization")})
        self.send_response(404)
        self.end_headers()


class _Redirector(_Recorder):
    target = ""

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.hits.append({"path": self.path, "auth": self.headers.get("Authorization")})
        self.send_response(302)
        self.send_header("Location", self.target)
        self.end_headers()


def _serve(handler: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_http_base_url_is_refused_without_allow_http(
    stub_server: str, tmp_path: Path, capsys
) -> None:
    """The bearer token is never sent in clear text unless explicitly allowed."""
    token_file = _token_file(tmp_path, f"PI_WIDGET_BACKEND_TOKEN={TOKEN}\n")
    args = ["--token-file", str(token_file), "--out", str(tmp_path / "o.json")]
    code = audit.main([*args, "--base-url", stub_server])
    assert code == 2
    assert _Handler.seen == []  # nothing was sent
    err = capsys.readouterr().err
    assert "https" in err and TOKEN not in err
    assert audit.main([*args, "--base-url", stub_server, "--allow-http"]) == 1


def test_redirect_to_another_host_never_carries_the_token(tmp_path: Path) -> None:
    """A 302 is not followed, so the token cannot leak to the redirect target."""
    _Recorder.hits = []
    _Redirector.hits = []
    other, other_thread = _serve(_Recorder)
    _Redirector.target = f"http://127.0.0.1:{other.server_address[1]}/evil"
    origin, origin_thread = _serve(_Redirector)
    try:
        token_file = _token_file(tmp_path, f"PI_WIDGET_BACKEND_TOKEN={TOKEN}\n")
        code = audit.main(
            [
                "--token-file",
                str(token_file),
                "--out",
                str(tmp_path / "o.json"),
                "--base-url",
                f"http://127.0.0.1:{origin.server_address[1]}/intel",
                "--allow-http",
            ]
        )
    finally:
        _stop(origin, origin_thread)
        _stop(other, other_thread)
    assert code == 2  # the catalogue could not be read
    assert _Redirector.hits  # the origin was asked
    assert _Recorder.hits == []  # the redirect target never saw a request


def test_proxy_environment_is_ignored(
    stub_server: str, tmp_path: Path, monkeypatch
) -> None:
    """HTTP(S)_PROXY must not route the token through a proxy."""
    _Recorder.hits = []
    proxy, proxy_thread = _serve(_Recorder)
    url = f"http://127.0.0.1:{proxy.server_address[1]}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    try:
        token_file = _token_file(tmp_path, f"PI_WIDGET_BACKEND_TOKEN={TOKEN}\n")
        code = audit.main(
            [
                "--token-file",
                str(token_file),
                "--out",
                str(tmp_path / "o.json"),
                "--base-url",
                stub_server,
                "--allow-http",
            ]
        )
    finally:
        _stop(proxy, proxy_thread)
    assert code == 1  # reached the stub directly
    assert _Recorder.hits == []


def test_unreachable_gateway_exits_cleanly_without_the_token(
    tmp_path: Path, capsys
) -> None:
    """A connection failure is a clear message (exit 2), never a traceback."""
    token_file = _token_file(tmp_path, f"PI_WIDGET_BACKEND_TOKEN={TOKEN}\n")
    code = audit.main(
        [
            "--token-file",
            str(token_file),
            "--out",
            str(tmp_path / "o.json"),
            "--base-url",
            "http://127.0.0.1:1/intel",
            "--allow-http",
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "unreachable" in err and TOKEN not in err


def _backend_client(monkeypatch, tmp_path: Path, *, allow: str | None):
    from fastapi.testclient import TestClient
    from openbb_portfolio_intel.widget_backend.main import app

    monkeypatch.setenv("PI_DEMO_MODE", "off")
    if allow is None:
        monkeypatch.delenv("PI_ALLOW_DEMO_ACCOUNT", raising=False)
    else:
        monkeypatch.setenv("PI_ALLOW_DEMO_ACCOUNT", allow)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("allow", [None, ""])
def test_demo_mark_is_not_a_selection_when_demo_account_not_allowed(
    monkeypatch, tmp_path: Path, allow
) -> None:
    """``account_id=demo`` with demo off and no opt-in is unavailable, not demo.

    An empty ``PI_ALLOW_DEMO_ACCOUNT`` (the compose override) counts as unset.
    """
    client = _backend_client(monkeypatch, tmp_path, allow=allow)
    response = client.get("/pi/context/book", params={"account_id": "demo"})
    assert response.status_code == 200
    assert response.headers["X-PI-Data-State"] == "unavailable"
    assert response.headers["X-PI-Data-Source"] == "none"


def test_demo_mark_is_a_selection_when_demo_account_allowed(
    monkeypatch, tmp_path: Path
) -> None:
    """With the opt-in the explicit demo book is still served as ``demo``."""
    client = _backend_client(monkeypatch, tmp_path, allow="1")
    response = client.get("/pi/context/book", params={"account_id": "demo"})
    assert response.headers["X-PI-Data-State"] == "demo"

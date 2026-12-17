r"""Opt-in live TLS test against a THROWAWAY MySQL (#1610).

Proves on a real server that the PDP connection helpers fail closed:
``required`` refuses a server without TLS, and connects (encrypted) to a server
with TLS. Skipped unless a DSN is supplied. Run once per server mode:

    # TLS off
    docker run -d --rm --name pdp-tls-smoke -p 127.0.0.1:34031:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4 --tls-version=''
    PDP_TLS_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34031' \
    PDP_TLS_SMOKE_SERVER=plain pytest -m integration <this file>

    (Before the plain run, log in once over the container's socket, e.g.
    ``docker exec pdp-tls-smoke mysql -uroot -p... -e "select 1"``, so
    caching_sha2_password can use its fast path for the loopback ``disabled``
    case without TLS.)

    # TLS on (8.4 auto-generates certs); optionally --require-secure-transport=ON
    docker run -d --rm --name pdp-tls-smoke -p 127.0.0.1:34031:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_TLS_SMOKE_DSN=... PDP_TLS_SMOKE_SERVER=tls pytest -m integration <this file>

Safety: loopback host only, never port 3306. Only that one endpoint is let
through the folder's socket block. Nothing is created or written.
"""

# pylint: disable=redefined-outer-name
# ruff: noqa: S105,S106,D103

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

import pymysql
import pymysql.connections
import pytest
from portfolio_utils.portfolio_db import _migrate
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mirror

pytestmark = pytest.mark.integration

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
CR_SSL_CONNECTION_ERROR = 2026


@dataclass(frozen=True)
class Server:
    """Validated throwaway-server settings."""

    host: str
    port: int
    user: str
    password: str
    mode: str  # "plain" or "tls"


@pytest.fixture(scope="module")
def server() -> Server:
    dsn = os.environ.get("PDP_TLS_SMOKE_DSN")
    mode = os.environ.get("PDP_TLS_SMOKE_SERVER", "")
    if not dsn:
        pytest.skip("set PDP_TLS_SMOKE_DSN and PDP_TLS_SMOKE_SERVER=plain|tls")
    if mode not in ("plain", "tls"):
        pytest.fail("PDP_TLS_SMOKE_SERVER must be 'plain' or 'tls'")
    parsed = urlparse(dsn)
    host, port = parsed.hostname or "", parsed.port or 0
    if host not in LOOPBACK:
        pytest.fail("PDP_TLS_SMOKE target must be a loopback host")
    if port == 3306 or not 1024 <= port <= 65535:
        pytest.fail("PDP_TLS_SMOKE port is refused (never 3306)")
    return Server(
        host,
        port,
        unquote(parsed.username or "root"),
        unquote(parsed.password or ""),
        mode,
    )


_REAL_CONNECT = socket.socket.connect
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _offline(request, server: Server) -> Iterator[None]:
    """Folder isolation plus ONE allowed endpoint (the throwaway server)."""
    request.getfixturevalue("isolated_network_and_db")
    blocked_connect, blocked_gai = socket.socket.connect, socket.getaddrinfo

    def connect(self, address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if isinstance(address, tuple) and address[:2] == (server.host, server.port):
            return _REAL_CONNECT(self, address, *args, **kwargs)
        return blocked_connect(self, address, *args, **kwargs)

    def getaddrinfo(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        if host == server.host and int(port or 0) == server.port:
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        return blocked_gai(host, port, *args, **kwargs)

    guarded_init = pymysql.connections.Connection.__init__
    real_init = getattr(guarded_init, "_fmp_guard_original", guarded_init)

    def endpoint_checked_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("host") != server.host or kwargs.get("port") != server.port:
            raise RuntimeError("TLS smoke may only connect to the throwaway server")
        return real_init(self, *args, **kwargs)

    pymysql.connections.Connection.__init__ = endpoint_checked_init  # type: ignore
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        pymysql.connections.Connection.__init__ = guarded_init  # type: ignore
        socket.socket.connect = blocked_connect  # type: ignore[method-assign]
        socket.getaddrinfo = blocked_gai  # type: ignore[assignment]


def _env(monkeypatch, server: Server, prefix: str, tls: str | None) -> None:
    for name, value in (
        ("HOST", server.host),
        ("PORT", str(server.port)),
        ("USER", server.user),
        ("PASSWORD", server.password),
        ("NAME", "openbb_snaptrade_cache"),
    ):
        monkeypatch.setenv(prefix + name, value)
    if tls is None:
        monkeypatch.delenv(prefix + "TLS", raising=False)
    else:
        monkeypatch.setenv(prefix + "TLS", tls)


def _cipher(conn) -> str:
    try:
        cur = conn.cursor()
        cur.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
        row = cur.fetchone()
        return row[1] if row else ""
    finally:
        conn.close()


# ---- TLS-off server: required fails closed --------------------------------------


@pytest.mark.parametrize("tls", [None, "required"])
def test_plain_server_required_fails_closed(monkeypatch, server, tls):
    if server.mode != "plain":
        pytest.skip("needs the TLS-off server")
    _env(monkeypatch, server, "PDP_PORTFOLIO_DB_", tls)
    with pytest.raises(pymysql.err.OperationalError) as exc:
        _migrate.default_connect(None)  # type: ignore[arg-type]
    assert exc.value.args[0] == CR_SSL_CONNECTION_ERROR


def test_plain_server_mirror_required_fails_closed(monkeypatch, server):
    if server.mode != "plain":
        pytest.skip("needs the TLS-off server")
    _env(monkeypatch, server, "PDP_MIRROR_DB_", None)
    with pytest.raises(pymysql.err.OperationalError) as exc:
        mirror._connect(None)  # type: ignore[arg-type]  # pylint: disable=protected-access
    assert exc.value.args[0] == CR_SSL_CONNECTION_ERROR


def test_plain_server_disabled_on_loopback_connects(monkeypatch, server):
    if server.mode != "plain":
        pytest.skip("needs the TLS-off server")
    _env(monkeypatch, server, "PDP_PORTFOLIO_DB_", "disabled")
    assert _cipher(_migrate.default_connect(None)) == ""  # type: ignore[arg-type]


# ---- TLS-on server: required connects, encrypted -------------------------------


@pytest.mark.parametrize("tls", [None, "required"])
def test_tls_server_required_connects_encrypted(monkeypatch, server, tls):
    if server.mode != "tls":
        pytest.skip("needs the TLS-on server")
    _env(monkeypatch, server, "PDP_PORTFOLIO_DB_", tls)
    assert _cipher(_migrate.default_connect(None))  # type: ignore[arg-type]


def test_tls_server_mirror_required_connects_encrypted(monkeypatch, server):
    if server.mode != "tls":
        pytest.skip("needs the TLS-on server")
    _env(monkeypatch, server, "PDP_MIRROR_DB_", None)
    assert _cipher(mirror._connect(None))  # type: ignore[arg-type]  # pylint: disable=protected-access


def test_tls_server_verify_rejects_untrusted_cert(monkeypatch, server):
    """The auto-generated server cert is not signed by a public CA."""
    if server.mode != "tls":
        pytest.skip("needs the TLS-on server")
    certifi = pytest.importorskip("certifi")
    _env(monkeypatch, server, "PDP_PORTFOLIO_DB_", "verify")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS_CA", certifi.where())
    with pytest.raises(pymysql.err.OperationalError):
        _migrate.default_connect(None)  # type: ignore[arg-type]

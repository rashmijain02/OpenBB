"""Prove the FS-006 offline harness: sockets denied, MySQL unreachable (#1546)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,import-outside-toplevel

from __future__ import annotations

import asyncio
import os
import socket
import urllib.request
from pathlib import Path

import pytest

from .isolation import (
    DEAD_DB_ENV,
    HOME_ENV_VARS,
    SocketBlockedError,
    apply_isolated_env,
    install_socket_block,
)


def test_socket_connect_fails() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(SocketBlockedError):
            sock.connect(("127.0.0.1", 9))
        with pytest.raises(SocketBlockedError):
            sock.connect_ex(("127.0.0.1", 9))
    finally:
        sock.close()


def test_create_connection_dns_and_http_fail() -> None:
    with pytest.raises(SocketBlockedError):
        socket.create_connection(("example.invalid", 80), timeout=1)
    with pytest.raises(SocketBlockedError):
        socket.getaddrinfo("api.snaptrade.com", 443)
    with pytest.raises(SocketBlockedError):
        urllib.request.urlopen("https://api.snaptrade.com/", timeout=1)  # noqa: S310


def test_udp_sendto_fails() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(SocketBlockedError):
            sock.sendto(b"x", ("127.0.0.1", 9))
    finally:
        sock.close()


def test_socketpair_and_asyncio_still_work() -> None:
    left, right = socket.socketpair()
    try:
        left.sendall(b"ping")
        assert right.recv(4) == b"ping"
    finally:
        left.close()
        right.close()

    async def _run() -> int:
        await asyncio.sleep(0)
        return 1

    assert asyncio.run(_run()) == 1


def test_block_restores_and_nests() -> None:
    restore_inner = install_socket_block()
    restore_inner()
    sock = socket.socket()
    try:
        with pytest.raises(SocketBlockedError):  # outer block still active
            sock.connect(("127.0.0.1", 9))
    finally:
        sock.close()


def test_environment_is_isolated(tmp_path: Path) -> None:
    for name in HOME_ENV_VARS:
        assert os.environ[name], name
        assert Path(os.environ[name]).is_dir()
    for name, value in DEAD_DB_ENV.items():
        assert os.environ[name] == value
    assert os.environ["DB_PORT"] == "1"
    assert "FMP_CACHED_TESTS_ALLOW_REAL_DB" not in os.environ


def test_apply_isolated_env_strips_snaptrade_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAPTRADE_CONSUMER_KEY", "should-not-survive")
    monkeypatch.setenv("FMP_CACHED_TESTS_ALLOW_REAL_DB", "1")
    monkeypatch.setenv("DB_HOST", "db.example")
    apply_isolated_env(monkeypatch, tmp_path / "fresh-home")
    assert "SNAPTRADE_CONSUMER_KEY" not in os.environ
    assert "FMP_CACHED_TESTS_ALLOW_REAL_DB" not in os.environ
    assert os.environ["DB_HOST"] == "127.0.0.1"
    assert os.environ["HOME"] == str(tmp_path / "fresh-home")


def test_mysql_dead_endpoint_cannot_be_reached() -> None:
    host, port = os.environ["MYSQL_HOST"], int(os.environ["MYSQL_PORT"])
    with pytest.raises(SocketBlockedError):
        socket.create_connection((host, port), timeout=1)


def test_pymysql_cannot_reach_a_server(monkeypatch: pytest.MonkeyPatch) -> None:
    pymysql = pytest.importorskip("pymysql")
    from pymysql import connections

    kwargs = {
        "host": os.environ["DB_HOST"],
        "port": int(os.environ["DB_PORT"]),
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "database": os.environ["DB_NAME"],
        "connect_timeout": 1,
    }
    # Layer 1: the package-level DB guard (tests/conftest.py), when installed.
    with pytest.raises(Exception):  # noqa: B017, PT011
        pymysql.connect(**kwargs)
    # Layer 2: with the DB guard removed, the socket block alone must stop it.
    init = connections.Connection.__init__
    monkeypatch.setattr(
        connections.Connection,
        "__init__",
        getattr(init, "_fmp_guard_original", init),
    )
    with pytest.raises(SocketBlockedError):
        pymysql.connect(**kwargs)


def test_asyncio_connect_is_blocked() -> None:
    async def _run() -> None:
        await asyncio.open_connection("127.0.0.1", 9)

    with pytest.raises(SocketBlockedError):
        asyncio.run(_run())

    async def _sock_connect() -> None:
        loop = asyncio.get_running_loop()
        sock = socket.socket()
        sock.setblocking(False)
        try:
            await loop.sock_connect(sock, ("127.0.0.1", 9))
        finally:
            sock.close()

    with pytest.raises(SocketBlockedError):
        asyncio.run(_sock_connect())

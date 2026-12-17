"""Shared offline-test isolation for the Fidelity/SnapTrade program (#1546).

Reusable by ``tests/snaptrade`` and ``tests/portfolio_db`` (and any later suite
that must never reach the network or a real MySQL server).

``isolated_network_and_db`` is an autouse-capable fixture that, per test:

* blocks every outbound socket (``connect``, ``connect_ex``, ``sendto``,
  ``create_connection``, DNS lookups) by raising :class:`SocketBlockedError`;
* points ``HOME``/``USERPROFILE``/``APPDATA``/``LOCALAPPDATA`` at a fresh temp
  dir and removes any inherited SnapTrade credentials;
* sets dead ``DB_*``/``MYSQL_*`` variables (``127.0.0.1:1``, user ``nobody``);
* removes ``FMP_CACHED_TESTS_ALLOW_REAL_DB``.

Wire it in with a conftest import::

    from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401

Everything in the fixture corpus is synthetic. The CANARY_* constants are the
values that must never appear in logs, exceptions or AI-visible output.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# Canary values (see fixtures/README.md). Obviously fake; searched for in logs.
CANARY_ACCOUNT_NUMBER = "CANARY-ACCT-0000-9999"
CANARY_SYMBOL = "CNRYX"
CANARY_AMOUNT = "987654.321"
CANARY_SECRETS = (
    "CANARY-CLIENT-ID-0000",
    "CANARY-CONSUMER-KEY-0000",
    "CANARY-SIGNATURE-0000",
)

DEAD_DB_ENV = {
    "DB_HOST": "127.0.0.1",
    "DB_PORT": "1",
    "DB_USER": "nobody",
    "DB_PASSWORD": "x",
    "DB_NAME": "nonexistent",
    "MYSQL_HOST": "127.0.0.1",
    "MYSQL_PORT": "1",
    "MYSQL_USER": "nobody",
    "MYSQL_PASSWORD": "x",
    "MYSQL_DATABASE": "nonexistent",
}
HOME_ENV_VARS = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")


class SocketBlockedError(RuntimeError):
    """Raised when a test tries to open a network connection.

    A ``RuntimeError`` (not ``OSError``) so code under test that swallows
    connection errors cannot hide the violation.
    """


_allow = threading.local()


def _blocked(*_args: Any, **_kwargs: Any) -> Any:
    if getattr(_allow, "depth", 0) > 0:
        return None
    raise SocketBlockedError("network access is blocked in SnapTrade program tests")


def install_socket_block() -> Callable[[], None]:
    """Block outbound sockets and DNS; return a callable that undoes it.

    ``socket.socketpair`` is exempt: on Windows it is built on a loopback
    ``connect`` that asyncio's event loop needs.
    """
    originals: dict[str, Any] = {}
    targets: list[tuple[Any, str]] = [
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket.socket, "sendto"),
        (socket, "getaddrinfo"),
        (socket, "gethostbyname"),
        (socket, "gethostbyname_ex"),
    ]
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_socketpair = socket.socketpair

    def guarded_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(_allow, "depth", 0) > 0:
            return orig_connect(self, *args, **kwargs)
        return _blocked()

    def guarded_connect_ex(self: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(_allow, "depth", 0) > 0:
            return orig_connect_ex(self, *args, **kwargs)
        return _blocked()

    def guarded_socketpair(*args: Any, **kwargs: Any) -> Any:
        _allow.depth = getattr(_allow, "depth", 0) + 1
        try:
            return orig_socketpair(*args, **kwargs)
        finally:
            _allow.depth -= 1

    replacements = {
        (socket.socket, "connect"): guarded_connect,
        (socket.socket, "connect_ex"): guarded_connect_ex,
    }
    for owner, name in targets:
        originals[(id(owner), name)] = (owner, name, owner.__dict__.get(name))
        setattr(owner, name, replacements.get((owner, name), _blocked))
    socket.socketpair = guarded_socketpair  # type: ignore[assignment]

    def restore() -> None:
        for owner, name, value in originals.values():
            if value is None:
                delattr(owner, name)
            else:
                setattr(owner, name, value)
        socket.socketpair = orig_socketpair  # type: ignore[assignment]

    return restore


def apply_isolated_env(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """Point HOME-like variables at ``home`` and install the dead DB env."""
    home.mkdir(parents=True, exist_ok=True)
    for name in HOME_ENV_VARS:
        monkeypatch.setenv(name, str(home))
    for name, value in DEAD_DB_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("FMP_CACHED_TESTS_ALLOW_REAL_DB", raising=False)
    for name in [n for n in os.environ if n.upper().startswith("SNAPTRADE")]:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def isolated_network_and_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[None]:
    """Deny the network and a real MySQL; isolate HOME. Use as autouse."""
    apply_isolated_env(monkeypatch, tmp_path / "home")
    restore = install_socket_block()
    try:
        yield
    finally:
        restore()


def load_fixture(relative: str) -> Any:
    """Load a JSON fixture; JSON floats become ``Decimal`` (never float)."""
    path = FIXTURES_DIR / relative
    with path.open(encoding="utf-8") as handle:
        return json.load(handle, parse_float=Decimal)


def load_manifest() -> dict[str, Any]:
    """Return the fixture manifest (operation, status, schema, edge tags)."""
    return load_fixture("manifest.json")  # type: ignore[no-any-return]

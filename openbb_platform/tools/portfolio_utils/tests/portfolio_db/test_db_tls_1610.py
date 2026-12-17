"""PDP MySQL connections require TLS, no plaintext fallback (#1610).

PyMySQL treats a missing or empty ``ssl`` argument as PREFERRED and falls back
to plaintext. ``Connection._ssl_required`` is True only for a non-empty ``ssl``
dict. These tests build a REAL ``pymysql.connections.Connection`` with
``defer_connect=True`` (no socket is opened) from the kwargs each call site
passes, and assert on the driver's own state.
"""

# ruff: noqa: S105,S106,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import ssl
from typing import Any

import pymysql
import pymysql.connections
import pytest
from portfolio_utils import db_tls
from portfolio_utils.portfolio_db import _migrate, legacy_import
from portfolio_utils.portfolio_db.read_api.settings import (
    ReaderConfigError,
    ReaderSettings,
)
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mirror
from portfolio_utils.snaptrade_cache.read_api.settings import (
    MirrorReaderConfigError,
    MirrorReaderSettings,
)

certifi = pytest.importorskip("certifi")
CA = certifi.where()  # any real PEM bundle; ``verify`` only loads it here


def deferred(**kwargs: Any) -> pymysql.connections.Connection:
    """Build a real PyMySQL Connection that never opens a socket.

    The session DB guard wraps ``Connection.__init__``; use the genuine one.
    """
    cls = pymysql.connections.Connection
    init = getattr(cls.__init__, "_fmp_guard_original", cls.__init__)
    conn = cls.__new__(cls)
    init(conn, defer_connect=True, **kwargs)
    return conn


@pytest.fixture
def captured(monkeypatch):
    """Route ``pymysql.connect`` to a deferred real Connection; keep the kwargs."""
    seen: list[dict[str, Any]] = []

    def fake_connect(**kwargs):
        seen.append(kwargs)
        return deferred(**kwargs)

    monkeypatch.setattr(pymysql, "connect", fake_connect)
    return seen


def assert_tls_required(conn) -> None:
    assert conn.ssl is True
    assert conn._ssl_required is True  # pylint: disable=protected-access


def assert_plaintext(conn) -> None:
    assert conn.ssl is False
    assert conn._ssl_required is False  # pylint: disable=protected-access


# ---- the shared helper ---------------------------------------------------------


def test_required_is_a_non_empty_ssl_dict_and_fails_closed():
    kw = db_tls.tls_kwargs("required", "db.example.internal")
    assert kw["ssl"]  # non-empty: an empty dict would mean PREFERRED
    conn = deferred(host="db.example.internal", **kw)
    assert_tls_required(conn)
    assert conn.ctx.verify_mode == ssl.CERT_NONE
    assert conn.ctx.check_hostname is False


def test_verify_checks_ca_and_hostname():
    kw = db_tls.tls_kwargs("verify", "db.example.internal", CA)
    conn = deferred(host="db.example.internal", **kw)
    assert_tls_required(conn)
    assert conn.ctx.verify_mode == ssl.CERT_REQUIRED
    assert conn.ctx.check_hostname is True


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", " LOCALHOST "])
def test_disabled_is_plaintext_on_loopback_only(host):
    kw = db_tls.tls_kwargs("disabled", host)
    assert kw == {"ssl_disabled": True}
    assert_plaintext(deferred(host=host.strip(), **kw))


@pytest.mark.parametrize("host", ["10.0.0.4", "db.example.internal", "", None])
def test_disabled_refused_for_non_loopback(host):
    with pytest.raises(db_tls.DbTlsError) as exc:
        db_tls.tls_kwargs("disabled", host)
    assert exc.value.code == "tls_disabled_non_loopback"


def test_no_ssl_argument_is_preferred_mode_baseline():
    """The bug: without ``ssl`` PyMySQL would silently accept plaintext."""
    conn = deferred(host="db.example.internal")
    assert conn._ssl_required is False  # pylint: disable=protected-access


@pytest.mark.parametrize("mode", ["", "preferred", "off", "true", "REQUIRED_X"])
def test_unknown_mode_refused(mode):
    if mode == "":
        assert db_tls.normalize_mode(mode) == "required"
        return
    with pytest.raises(db_tls.DbTlsError) as exc:
        db_tls.tls_kwargs(mode, "127.0.0.1")
    assert exc.value.code == "tls_mode_invalid"


def test_verify_needs_a_real_ca_file(tmp_path):
    empty = tmp_path / "empty.pem"
    empty.write_bytes(b"")
    for ca in (None, "", str(tmp_path / "missing.pem"), str(empty), str(tmp_path)):
        with pytest.raises(db_tls.DbTlsError) as exc:
            db_tls.tls_kwargs("verify", "db.example.internal", ca)
        assert exc.value.code == "tls_ca_missing"
        assert str(tmp_path) not in str(exc.value)  # no paths in messages


def test_env_default_is_required():
    kw = db_tls.tls_kwargs_from_env("PDP_X_DB_", "db.example.internal", {})
    assert_tls_required(deferred(host="db.example.internal", **kw))


# ---- call sites: every PDP connection defaults to required -----------------------

_PORTFOLIO = {
    "PDP_PORTFOLIO_DB_HOST": "db.example.internal",
    "PDP_PORTFOLIO_DB_PORT": "3307",
    "PDP_PORTFOLIO_DB_USER": "u",
    "PDP_PORTFOLIO_DB_PASSWORD": "p",
    "PDP_PORTFOLIO_DB_NAME": "openbb_portfolio",
}
_MIRROR = {
    "PDP_MIRROR_DB_HOST": "db.example.internal",
    "PDP_MIRROR_DB_PORT": "3307",
    "PDP_MIRROR_DB_USER": "u",
    "PDP_MIRROR_DB_PASSWORD": "p",
    "PDP_MIRROR_DB_NAME": "openbb_snaptrade_cache",
}
_LEGACY = {
    "PDP_LEGACY_DB_HOST": "db.example.internal",
    "PDP_LEGACY_DB_USER": "u",
    "PDP_LEGACY_DB_PASSWORD": "p",
}


def _setenv(monkeypatch, values):
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def test_migrate_default_connect_requires_tls(monkeypatch, captured):
    _setenv(monkeypatch, _PORTFOLIO)
    monkeypatch.delenv("PDP_PORTFOLIO_DB_TLS", raising=False)
    assert_tls_required(_migrate.default_connect("openbb_portfolio"))


def test_connector_control_and_legacy_import_prefixes_require_tls(
    monkeypatch, captured
):
    """``connector_control_mysql`` and ``legacy_import`` use ``default_connect``."""
    _setenv(monkeypatch, _LEGACY)
    monkeypatch.delenv("PDP_LEGACY_DB_TLS", raising=False)
    conn = legacy_import.default_connect(None, legacy_import.LEGACY_ENV_PREFIX)  # type: ignore[arg-type]
    assert_tls_required(conn)


@pytest.mark.parametrize(
    ("mode", "host", "required"),
    [("required", "db.example.internal", True), ("disabled", "127.0.0.1", False)],
)
def test_migrate_default_connect_modes(monkeypatch, captured, mode, host, required):
    _setenv(monkeypatch, _PORTFOLIO)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_HOST", host)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS", mode)
    conn = _migrate.default_connect("openbb_portfolio")
    (assert_tls_required if required else assert_plaintext)(conn)


def test_migrate_default_connect_verify(monkeypatch, captured):
    _setenv(monkeypatch, _PORTFOLIO)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS", "verify")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS_CA", CA)
    conn = _migrate.default_connect("openbb_portfolio")
    assert_tls_required(conn)
    assert conn.ctx.check_hostname is True


def test_migrate_refuses_disabled_on_remote_host(monkeypatch, captured):
    _setenv(monkeypatch, _PORTFOLIO)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS", "disabled")
    with pytest.raises(_migrate.MissingSettings, match="tls_disabled_non_loopback"):
        _migrate.default_connect("openbb_portfolio")
    assert not captured  # refused before any connection attempt


def test_mirror_migration_connect_requires_tls(monkeypatch, captured):
    _setenv(monkeypatch, _MIRROR)
    monkeypatch.delenv("PDP_MIRROR_DB_TLS", raising=False)
    # ``connect()`` (used by MirrorRepository) wraps ``_connect`` + autocommit(False)
    conn = mirror._connect("openbb_snaptrade_cache")  # pylint: disable=protected-access
    assert_tls_required(conn)


def test_mirror_check_settings_refuses_disabled_on_remote(monkeypatch, captured):
    _setenv(monkeypatch, _MIRROR)
    monkeypatch.setenv("PDP_MIRROR_DB_TLS", "disabled")
    with pytest.raises(ValueError, match="tls_disabled_non_loopback"):
        mirror.check_settings("openbb_snaptrade_cache")
    assert not captured


def test_reader_settings_require_tls(monkeypatch, captured):
    settings = ReaderSettings.from_env(dict(_PORTFOLIO))
    assert settings.tls == "required"
    assert_tls_required(settings.connect())


def test_reader_settings_refuse_disabled_on_remote():
    env = dict(_PORTFOLIO, PDP_PORTFOLIO_DB_TLS="disabled")
    with pytest.raises(ReaderConfigError, match="tls_disabled_non_loopback"):
        ReaderSettings.from_env(env)


def test_reader_settings_verify_and_bad_mode(captured):
    env = dict(_PORTFOLIO, PDP_PORTFOLIO_DB_TLS="verify", PDP_PORTFOLIO_DB_TLS_CA=CA)
    assert ReaderSettings.from_env(env).connect().ctx.check_hostname is True
    with pytest.raises(ReaderConfigError, match="tls_mode_invalid"):
        ReaderSettings.from_env(dict(_PORTFOLIO, PDP_PORTFOLIO_DB_TLS="preferred"))


def test_mirror_reader_settings_require_tls(captured):
    settings = MirrorReaderSettings.from_env(dict(_MIRROR))
    assert_tls_required(settings.connect())
    with pytest.raises(MirrorReaderConfigError, match="tls_disabled_non_loopback"):
        MirrorReaderSettings.from_env(dict(_MIRROR, PDP_MIRROR_DB_TLS="disabled"))


def test_password_not_in_settings_repr():
    env = dict(_PORTFOLIO, PDP_PORTFOLIO_DB_TLS="verify", PDP_PORTFOLIO_DB_TLS_CA=CA)
    assert "'p'" not in repr(ReaderSettings.from_env(env))


def test_snapshot_publisher_connect_requires_tls(monkeypatch, captured):
    """FS-027 publisher (``PDP_PUBLISHER_DB_*``) goes through ``default_connect``."""
    from portfolio_utils.portfolio_db.publish import (  # pylint: disable=import-outside-toplevel
        snapshots,
    )

    for name, value in _PORTFOLIO.items():
        monkeypatch.setenv(name.replace("PORTFOLIO", "PUBLISHER"), value)
    monkeypatch.delenv("PDP_PUBLISHER_DB_TLS", raising=False)
    real = pymysql.connect

    def no_autocommit(**kwargs):
        conn = real(**kwargs)
        conn.autocommit = lambda _value: None  # deferred: no server round trip
        return conn

    monkeypatch.setattr(pymysql, "connect", no_autocommit)
    assert_tls_required(snapshots.connect_publisher())
    monkeypatch.setenv("PDP_PUBLISHER_DB_TLS", "disabled")
    with pytest.raises(_migrate.MissingSettings, match="tls_disabled_non_loopback"):
        snapshots.connect_publisher()

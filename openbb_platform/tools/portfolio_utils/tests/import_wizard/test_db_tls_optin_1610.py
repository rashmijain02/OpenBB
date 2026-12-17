"""Opt-in TLS for the legacy ``DB_*`` connections (#1610).

The import wizard and the legacy scripts keep PyMySQL's current behaviour
(PREFERRED: TLS if offered, plaintext otherwise) unless ``PORTFOLIO_DB_TLS`` is
set. Flipping the default needs an owner G2 decision (TODO(#1610) in the code).
Each case builds a REAL deferred ``pymysql.connections.Connection`` (no socket).
"""

# ruff: noqa: S105,S106,D103
# pylint: disable=protected-access

from __future__ import annotations

from typing import Any

import pymysql
import pymysql.connections
import pytest
from portfolio_utils import db_tls
from portfolio_utils.import_wizard import (
    account_register,
    migrate_bank_transactions,
    publish,
)


def deferred(**kwargs: Any) -> pymysql.connections.Connection:
    cls = pymysql.connections.Connection
    init = getattr(cls.__init__, "_fmp_guard_original", cls.__init__)
    conn = cls.__new__(cls)
    init(conn, defer_connect=True, **kwargs)
    return conn


@pytest.fixture
def captured(monkeypatch):
    seen: list[dict[str, Any]] = []

    def fake_connect(**kwargs):
        seen.append(kwargs)
        return deferred(**kwargs)

    monkeypatch.setattr(pymysql, "connect", fake_connect)
    monkeypatch.setenv("DB_HOST", "db.example.internal")
    monkeypatch.delenv("PORTFOLIO_DB_TLS", raising=False)
    monkeypatch.delenv("PORTFOLIO_DB_TLS_CA", raising=False)
    return seen


SITES = {
    "publish.mysql_target": lambda: publish.mysql_target("wizard_db").connect(),
    "account_register._connect": lambda: account_register._connect("wizard_db"),
    "migrate_bank_transactions._connect": lambda: (
        migrate_bank_transactions._connect("wizard_db")
    ),
}


@pytest.mark.parametrize("site", sorted(SITES))
def test_default_unchanged_without_opt_in(captured, site):
    conn = SITES[site]()
    assert "ssl" not in captured[-1] and "ssl_disabled" not in captured[-1]
    assert conn._ssl_required is False


@pytest.mark.parametrize("site", sorted(SITES))
def test_opt_in_required(monkeypatch, captured, site):
    monkeypatch.setenv("PORTFOLIO_DB_TLS", "required")
    conn = SITES[site]()
    assert conn.ssl is True
    assert conn._ssl_required is True


@pytest.mark.parametrize("site", sorted(SITES))
def test_opt_in_disabled_refused_for_remote_host(monkeypatch, captured, site):
    monkeypatch.setenv("PORTFOLIO_DB_TLS", "disabled")
    with pytest.raises(db_tls.DbTlsError):
        SITES[site]()
    assert not captured


def test_apply_opt_in_tls_for_legacy_params(monkeypatch):
    monkeypatch.delenv("PORTFOLIO_DB_TLS", raising=False)
    params = {"host": "db.example.internal", "user": "u"}
    assert db_tls.apply_opt_in_tls(dict(params)) == params
    monkeypatch.setenv("PORTFOLIO_DB_TLS", "required")
    out = db_tls.apply_opt_in_tls(dict(params))
    conn = deferred(**out)
    assert conn._ssl_required is True


def test_legacy_script_connect_opt_in(monkeypatch, captured):
    """``fetch_position_history._connect`` stands in for the legacy scripts."""
    database = pytest.importorskip("openbb_fmp_cached.utils.database")
    from portfolio_utils import (  # pylint: disable=import-outside-toplevel
        fetch_position_history,
    )

    class FakeConfig:  # pylint: disable=too-few-public-methods
        @property
        def connection_params(self):
            return {"host": "db.example.internal", "user": "u", "password": "p"}

    monkeypatch.setattr(database, "DatabaseConfig", FakeConfig)
    conn = fetch_position_history._connect("x")
    assert conn._ssl_required is False
    monkeypatch.setenv("PORTFOLIO_DB_TLS", "required")
    conn = fetch_position_history._connect("x")
    assert conn._ssl_required is True

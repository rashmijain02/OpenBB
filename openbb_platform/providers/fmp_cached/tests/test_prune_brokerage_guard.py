"""#1554 (PRD 15.4): FMP prune jobs never run against a brokerage schema.

``openbb_snaptrade_cache`` and ``openbb_portfolio`` hold durable brokerage
evidence and canonical facts. Freshness expiry is not retention expiry, so the
fmp_cached prune refuses them whatever its table allowlist says.
"""

# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import pytest
from openbb_fmp_cached.utils import cache_prune, cache_schema, database


class _Pool:
    def __init__(self, name: str) -> None:
        self.connection_params = {
            "host": "db.invalid",
            "port": 3307,
            "user": "cache_user",
            "password": "synthetic-pw",  # noqa: S105 - synthetic
            "database": name,
        }


@pytest.fixture
def no_sql(monkeypatch):
    calls: list[str] = []

    def record(query, params=()):
        calls.append(query)
        raise AssertionError("no SQL may run against a brokerage schema")

    monkeypatch.setattr(cache_schema, "execute_query", record)
    return calls


@pytest.mark.parametrize(
    "name", ["openbb_snaptrade_cache", "openbb_portfolio", "OPENBB_PORTFOLIO"]
)
def test_prune_refuses_brokerage_schema_before_any_sql(monkeypatch, no_sql, name):
    monkeypatch.setattr(database, "get_connection_pool", lambda: _Pool(name))
    with pytest.raises(ValueError, match="never pruned"):
        cache_schema.prune_expired_cache(dry_run=True)
    with pytest.raises(ValueError, match="never pruned"):
        cache_schema.cleanup_expired_cache()
    assert no_sql == []


def test_prune_refuses_a_request_scoped_brokerage_override(monkeypatch, no_sql):
    monkeypatch.setattr(
        database, "get_connection_pool", lambda: _Pool("openbb_snaptrade_cache")
    )
    with pytest.raises(ValueError):
        cache_schema.prune_expired_cache(tables=["equity_quote"])
    assert no_sql == []


def test_cli_exits_2_and_deletes_nothing(monkeypatch, no_sql, capsys):
    monkeypatch.setattr(
        database, "get_connection_pool", lambda: _Pool("openbb_portfolio")
    )
    assert cache_prune.main(["--apply"]) == 2
    err = capsys.readouterr().err
    assert "never pruned" in err and "synthetic-pw" not in err
    assert no_sql == []


def test_guard_constant_names_both_brokerage_schemas():
    assert (
        frozenset({"openbb_snaptrade_cache", "openbb_portfolio"})
        == database.BROKERAGE_SCHEMAS
    )


def test_fmp_cache_database_is_still_prunable(monkeypatch):
    monkeypatch.setattr(
        database, "get_connection_pool", lambda: _Pool("openbb_fmp_cache_test")
    )
    database.refuse_brokerage_database("prune")  # no exception

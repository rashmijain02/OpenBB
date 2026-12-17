"""#1554 (PRD 15.4): the MCP ephemeral prune never runs on a brokerage schema."""

# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import pytest
from openbb_fmp_cached.utils import database
from openbb_fmp_cached_mcp.store import MySqlDatabase, Store


class _Pool:
    def __init__(self, name: str) -> None:
        self.connection_params = {"host": "db.invalid", "database": name}


@pytest.mark.parametrize("name", ["openbb_snaptrade_cache", "openbb_portfolio"])
def test_prune_ephemeral_refuses_brokerage_schema(monkeypatch, name):
    calls: list[str] = []
    monkeypatch.setattr(database, "get_connection_pool", lambda: _Pool(name))
    monkeypatch.setattr(database, "execute_query", lambda q, p=(): calls.append(q) or 0)
    with pytest.raises(ValueError, match="never pruned"):
        Store(MySqlDatabase()).prune_ephemeral()
    assert calls == []


def test_prune_ephemeral_runs_on_the_fmp_cache(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        database, "get_connection_pool", lambda: _Pool("openbb_fmp_cache_test")
    )
    monkeypatch.setattr(database, "execute_query", lambda q, p=(): calls.append(q) or 0)
    Store(MySqlDatabase()).prune_ephemeral()
    assert len(calls) == 1 and calls[0].startswith("DELETE FROM fmp_mcp_ephemeral")

"""Opt-in live test: snaptrade_cached provider on a THROWAWAY MySQL 8 (#1562).

Reuses the seeded canonical world of ``test_read_api_live`` (real migrations,
real grant text) and drives the provider's fetchers over a real pymysql
connection held by a user with only the ``pdp_reader`` role. Skipped unless
``PDP_DDL_SMOKE_DSN`` names a loopback, non-3306 server and the provider
package is importable, e.g.::

    docker run -d --rm --name pdp-provider -p 127.0.0.1:34018:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34018' pytest -m integration \
        tests/portfolio_db/test_snaptrade_cached_provider_live.py

All rows are synthetic; schemas and users are dropped afterwards.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: D103, F401, F811

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.portfolio_db.read_api.settings import ReaderSettings

from .test_ddl_live_smoke import _exec, _offline, applied, schemas, smoke
from .test_read_api_live import World, world

pytestmark = pytest.mark.integration

provider = pytest.importorskip("openbb_snaptrade_cached")
# pylint: disable=wrong-import-position,wrong-import-order
from openbb_snaptrade_cached.models.accounts import (  # noqa: E402
    SnapTradeCachedAccountsFetcher,
)
from openbb_snaptrade_cached.models.balances import (  # noqa: E402
    SnapTradeCachedBalancesFetcher,
)
from openbb_snaptrade_cached.models.positions import (  # noqa: E402
    SnapTradeCachedPositionsFetcher,
)
from openbb_snaptrade_cached.utils import reader  # noqa: E402


@pytest.fixture
def live_provider(world: World, monkeypatch) -> Iterator[World]:
    """Point the provider at the seeded schema as a pdp_reader-only user."""
    applied = world.schemas
    db = applied.core_db
    admin = applied.admin(db)
    name = f"{applied.tag}_u_prov"
    password = uuid.uuid4().hex
    try:
        _exec(admin, f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'")
        _exec(admin, f"GRANT '{applied.tag}_pdp_reader' TO '{name}'@'%'")
        _exec(admin, f"SET DEFAULT ROLE ALL TO '{name}'@'%'")
        applied.users.append(name)
    finally:
        admin.close()
    settings = ReaderSettings(applied.cfg.host, applied.cfg.port, name, password, db)
    monkeypatch.setattr(
        reader,
        "service_factory",
        lambda: ReadService(PortfolioReadRepository(settings.connect, db)),
    )
    monkeypatch.setenv(reader.OWNER_ENV, world.owner)
    yield world


def _fetch(fetcher, params):
    return asyncio.run(fetcher.fetch_data(params, {}))


def test_live_provider_reads_exact_decimals_as_reader(live_provider: World) -> None:
    out = _fetch(SnapTradeCachedPositionsFetcher, {"account_id": live_provider.account})
    assert out.metadata["cache_state"] in {"hit", "stale"}  # never refreshed
    by = {r.symbol: r for r in out.result}
    assert by["SYNA"].market_value == Decimal("0E-8")  # a real zero, not null
    assert by["SYNB"].market_value == Decimal("1234567890123456.12345678")
    assert by["SYNC"].market_value is None
    assert by["SYNC"].market_value_state == "absent"
    assert all(r.privacy_classification == "private_no_model" for r in out.result)


def test_live_provider_verified_empty_miss_and_unsupported(
    live_provider: World,
) -> None:
    empty = _fetch(
        SnapTradeCachedBalancesFetcher, {"account_id": live_provider.account}
    )
    assert empty.metadata["cache_state"] == "verified-empty"
    assert empty.result == []
    miss = _fetch(SnapTradeCachedBalancesFetcher, {"account_id": live_provider.deposit})
    assert miss.metadata["cache_state"] == "miss" and miss.result is None
    unsupported = _fetch(
        SnapTradeCachedPositionsFetcher, {"account_id": live_provider.deposit}
    )
    assert unsupported.metadata["cache_state"] == "unsupported"


def test_live_provider_is_owner_scoped(live_provider: World) -> None:
    accounts = _fetch(SnapTradeCachedAccountsFetcher, {})
    ids = {a.id for a in accounts.result}
    assert live_provider.other_account not in ids and len(ids) == 2
    with pytest.raises(reader.SnapTradeCachedError) as info:
        _fetch(
            SnapTradeCachedPositionsFetcher,
            {"account_id": live_provider.other_account},
        )
    assert info.value.code == "not_found"

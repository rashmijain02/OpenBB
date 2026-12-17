"""snaptrade_cached: DB-only OpenBB provider over ``openbb_portfolio`` (#1562).

Reads accepted canonical facts through the FS-019 read service as
``pdp_reader``. It holds no SnapTrade credentials, never imports the worker
adapter (``portfolio_utils.snaptrade``) and never calls upstream: a cache
miss returns ``cache_state`` instead. Models are provider-specific and no core
router is registered, so nothing is routed or MCP-inventoried by default; see
:mod:`.capability_policy`.
"""

from openbb_core.provider.abstract.provider import Provider

from openbb_snaptrade_cached.models.accounts import SnapTradeCachedAccountsFetcher
from openbb_snaptrade_cached.models.activities import (
    SnapTradeCachedActivitiesFetcher,
)
from openbb_snaptrade_cached.models.balances import SnapTradeCachedBalancesFetcher
from openbb_snaptrade_cached.models.positions import (
    SnapTradeCachedPositionsFetcher,
)

snaptrade_cached_provider = Provider(
    name="snaptrade_cached",
    website="https://snaptrade.com",
    description=(
        "Read-only, DB-only access to brokerage facts (Fidelity via SnapTrade) "
        "already accepted into the local canonical portfolio database. Never "
        "contacts SnapTrade or a broker; private/no-model data."
    ),
    credentials=None,
    fetcher_dict={
        "SnapTradeCachedAccounts": SnapTradeCachedAccountsFetcher,
        "SnapTradeCachedPositions": SnapTradeCachedPositionsFetcher,
        "SnapTradeCachedBalances": SnapTradeCachedBalancesFetcher,
        "SnapTradeCachedActivities": SnapTradeCachedActivitiesFetcher,
    },
    repr_name="SnapTrade (cached, DB-only)",
)

__all__ = ["snaptrade_cached_provider"]

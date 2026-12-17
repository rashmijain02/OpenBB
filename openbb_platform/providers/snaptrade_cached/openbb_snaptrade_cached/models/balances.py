"""snaptrade_cached balances (#1562, FS-021): one published snapshot."""

# pylint: disable=unused-argument

from __future__ import annotations

from decimal import Decimal
from typing import Any

from openbb_core.provider.abstract.annotated_result import AnnotatedResult
from openbb_core.provider.abstract.fetcher import Fetcher
from pydantic import Field

from ..utils import reader
from ..utils.base import (
    SnapTradeCachedData,
    SnapTradeCachedSnapshotQueryParams,
    ValueState,
    annotate,
)


class SnapTradeCachedBalancesQueryParams(SnapTradeCachedSnapshotQueryParams):
    """Balances of one account, optionally as known at ``as_of``."""


class SnapTradeCachedBalancesData(SnapTradeCachedData):
    """One balance component in one currency."""

    component: str = Field(description="Balance component.")
    currency: str = Field(description="ISO currency; XXX when unreported.")
    amount: Decimal | None = Field(default=None, description="Amount.")
    amount_state: ValueState = Field(description="State of amount.")
    sign_convention: str | None = Field(default=None, description="Sign rule.")


class SnapTradeCachedBalancesFetcher(
    Fetcher[SnapTradeCachedBalancesQueryParams, list[SnapTradeCachedBalancesData]]
):
    """DB-only balances read; never calls SnapTrade."""

    require_credentials = False

    @staticmethod
    def transform_query(params: dict[str, Any]) -> SnapTradeCachedBalancesQueryParams:
        """Validate the query (live/refresh flags refused)."""
        return SnapTradeCachedBalancesQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: SnapTradeCachedBalancesQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Read one page of the effective (or ``as_of``) generation."""
        return await reader.read(
            lambda svc, owner: svc.read_resource(
                owner,
                query.account_id,
                "balances",
                cursor=query.cursor,
                limit=query.limit,
                as_of=query.as_of,
            )
        )

    @staticmethod
    def transform_data(
        query: SnapTradeCachedBalancesQueryParams,
        data: dict[str, Any],
        **kwargs: Any,
    ) -> AnnotatedResult[list[SnapTradeCachedBalancesData]]:
        """Return rows plus ``cache_state`` metadata."""
        return annotate(data, SnapTradeCachedBalancesData)

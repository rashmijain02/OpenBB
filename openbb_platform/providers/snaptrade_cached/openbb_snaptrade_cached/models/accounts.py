"""snaptrade_cached accounts (#1562, FS-021): the owner's canonical accounts."""

# pylint: disable=unused-argument

from __future__ import annotations

from typing import Any

from openbb_core.provider.abstract.annotated_result import AnnotatedResult
from openbb_core.provider.abstract.fetcher import Fetcher
from pydantic import Field

from ..utils import reader
from ..utils.base import SnapTradeCachedData, SnapTradeCachedQueryParams, annotate


class SnapTradeCachedAccountsQueryParams(SnapTradeCachedQueryParams):
    """Accounts query: paging only."""


class SnapTradeCachedAccountsData(SnapTradeCachedData):
    """One non-excluded canonical account (masked label only)."""

    id: str = Field(description="Canonical account id (UUID).")
    account_kind: str = Field(description="Account kind (PRD 13.5).")
    institution: str | None = Field(default=None, description="Institution.")
    masked_label: str | None = Field(default=None, description="Masked label.")
    base_currency: str = Field(description="ISO currency; XXX when unreported.")
    lifecycle: str = Field(description="Account lifecycle state.")


class SnapTradeCachedAccountsFetcher(
    Fetcher[SnapTradeCachedAccountsQueryParams, list[SnapTradeCachedAccountsData]]
):
    """DB-only accounts read; never calls SnapTrade."""

    require_credentials = False

    @staticmethod
    def transform_query(params: dict[str, Any]) -> SnapTradeCachedAccountsQueryParams:
        """Validate the query (live/refresh flags refused)."""
        return SnapTradeCachedAccountsQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: SnapTradeCachedAccountsQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Read one page of accounts from ``openbb_portfolio``."""
        return await reader.read(
            lambda svc, owner: svc.list_accounts(
                owner, cursor=query.cursor, limit=query.limit
            )
        )

    @staticmethod
    def transform_data(
        query: SnapTradeCachedAccountsQueryParams,
        data: dict[str, Any],
        **kwargs: Any,
    ) -> AnnotatedResult[list[SnapTradeCachedAccountsData]]:
        """Return rows plus ``cache_state`` metadata."""
        return annotate(data, SnapTradeCachedAccountsData)

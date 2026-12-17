"""snaptrade_cached positions (#1562, FS-021): one published snapshot."""

# pylint: disable=unused-argument

from __future__ import annotations

from datetime import date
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


class SnapTradeCachedPositionsQueryParams(SnapTradeCachedSnapshotQueryParams):
    """Positions of one account, optionally as known at ``as_of``."""


class SnapTradeCachedPositionsData(SnapTradeCachedData):
    """One position row; each value keeps its state (zero is not null)."""

    instrument_id: str = Field(description="Canonical instrument id.")
    position_discriminator: str = Field(description="Row discriminator.")
    row_kind: str = Field(description="Row kind.")
    symbol: str | None = Field(default=None, description="Primary symbol.")
    instrument_kind: str | None = Field(default=None, description="Kind.")
    instrument_description: str | None = Field(default=None, description="Name.")
    analytics_support: str | None = Field(default=None, description="Support.")
    units: Decimal | None = Field(default=None, description="Units.")
    units_state: ValueState = Field(description="State of units.")
    price: Decimal | None = Field(default=None, description="Price.")
    price_state: ValueState = Field(description="State of price.")
    market_value: Decimal | None = Field(default=None, description="Value.")
    market_value_state: ValueState = Field(description="State of value.")
    cost_basis_total: Decimal | None = Field(default=None, description="Cost.")
    cost_basis_total_state: ValueState = Field(description="State of cost.")
    cost_basis_per_unit: Decimal | None = Field(default=None, description="Unit.")
    cost_basis_per_unit_state: ValueState = Field(description="State.")
    currency: str = Field(description="ISO currency; XXX when unreported.")
    cash_equivalent: bool | None = Field(default=None, description="Cash-like.")
    counted_in_cash: str | None = Field(default=None, description="Cash rule.")
    acquired_date: date | None = Field(default=None, description="Acquired.")
    term: str | None = Field(default=None, description="Holding term.")


class SnapTradeCachedPositionsFetcher(
    Fetcher[SnapTradeCachedPositionsQueryParams, list[SnapTradeCachedPositionsData]]
):
    """DB-only positions read; a miss is ``cache_state=miss``, never a fetch."""

    require_credentials = False

    @staticmethod
    def transform_query(params: dict[str, Any]) -> SnapTradeCachedPositionsQueryParams:
        """Validate the query (live/refresh flags refused)."""
        return SnapTradeCachedPositionsQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: SnapTradeCachedPositionsQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Read one page of the effective (or ``as_of``) generation."""
        return await reader.read(
            lambda svc, owner: svc.read_resource(
                owner,
                query.account_id,
                "positions",
                cursor=query.cursor,
                limit=query.limit,
                as_of=query.as_of,
            )
        )

    @staticmethod
    def transform_data(
        query: SnapTradeCachedPositionsQueryParams,
        data: dict[str, Any],
        **kwargs: Any,
    ) -> AnnotatedResult[list[SnapTradeCachedPositionsData]]:
        """Return rows plus ``cache_state`` metadata."""
        return annotate(data, SnapTradeCachedPositionsData)

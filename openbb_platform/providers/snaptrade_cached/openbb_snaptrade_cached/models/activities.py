"""snaptrade_cached activities (#1562, FS-021): effective activity revisions."""

# pylint: disable=unused-argument

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from openbb_core.provider.abstract.annotated_result import AnnotatedResult
from openbb_core.provider.abstract.fetcher import Fetcher
from pydantic import Field

from ..utils import reader
from ..utils.base import (
    SnapTradeCachedAccountQueryParams,
    SnapTradeCachedData,
    ValueState,
    annotate,
)


class SnapTradeCachedActivitiesQueryParams(SnapTradeCachedAccountQueryParams):
    """Activities of one account in an optional trade-date window."""

    start_date: date | None = Field(default=None, description="First trade date.")
    end_date: date | None = Field(default=None, description="Last trade date.")


class SnapTradeCachedActivitiesData(SnapTradeCachedData):
    """One activity at its effective revision."""

    id: str = Field(description="Canonical activity id.")
    activity_class: str = Field(description="Activity class.")
    trade_date: date | None = Field(default=None, description="Trade date.")
    trade_at: datetime | None = Field(default=None, description="Trade instant.")
    time_precision: str | None = Field(default=None, description="Precision.")
    settle_date: date | None = Field(default=None, description="Settle date.")
    instrument_id: str | None = Field(default=None, description="Instrument.")
    revision_no: int = Field(description="Effective revision number.")
    valid_as_of: datetime | None = Field(default=None, description="Valid as of.")
    observed_at: datetime | None = Field(default=None, description="Observed.")
    original_type: str | None = Field(default=None, description="Source type.")
    units: Decimal | None = Field(default=None, description="Units.")
    units_state: ValueState = Field(description="State of units.")
    price: Decimal | None = Field(default=None, description="Price.")
    price_state: ValueState = Field(description="State of price.")
    amount: Decimal | None = Field(default=None, description="Amount.")
    amount_state: ValueState = Field(description="State of amount.")
    fee: Decimal | None = Field(default=None, description="Fee.")
    fee_state: ValueState = Field(description="State of fee.")
    commission: Decimal | None = Field(default=None, description="Commission.")
    commission_state: ValueState = Field(description="State of commission.")
    accrued_interest: Decimal | None = Field(default=None, description="Accrued.")
    accrued_interest_state: ValueState = Field(description="State of accrued.")
    fx_rate: Decimal | None = Field(default=None, description="FX rate.")
    fx_rate_state: ValueState = Field(description="State of FX rate.")
    currency: str = Field(description="ISO currency; XXX when unreported.")
    description: str | None = Field(default=None, description="Description.")


class SnapTradeCachedActivitiesFetcher(
    Fetcher[SnapTradeCachedActivitiesQueryParams, list[SnapTradeCachedActivitiesData]]
):
    """DB-only activities read; never calls SnapTrade."""

    require_credentials = False

    @staticmethod
    def transform_query(
        params: dict[str, Any],
    ) -> SnapTradeCachedActivitiesQueryParams:
        """Validate the query (live/refresh flags refused)."""
        return SnapTradeCachedActivitiesQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: SnapTradeCachedActivitiesQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Read one page of effective activities."""
        return await reader.read(
            lambda svc, owner: svc.read_resource(
                owner,
                query.account_id,
                "activities",
                cursor=query.cursor,
                limit=query.limit,
                start_date=query.start_date,
                end_date=query.end_date,
            )
        )

    @staticmethod
    def transform_data(
        query: SnapTradeCachedActivitiesQueryParams,
        data: dict[str, Any],
        **kwargs: Any,
    ) -> AnnotatedResult[list[SnapTradeCachedActivitiesData]]:
        """Return rows plus ``cache_state`` metadata."""
        return annotate(data, SnapTradeCachedActivitiesData)

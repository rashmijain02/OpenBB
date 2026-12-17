"""Shared query/data bases of the snaptrade_cached models (#1562, FS-021)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from openbb_core.provider.abstract.annotated_result import AnnotatedResult
from openbb_core.provider.abstract.data import Data
from openbb_core.provider.abstract.query_params import QueryParams
from portfolio_utils import ai_privacy
from portfolio_utils.portfolio_db.read_api.service import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    PRIVATE_SOURCE,
)
from pydantic import ConfigDict, Field, model_validator

from . import reader

#: VSTATE of a value column: only ``value`` ever carries a number.
ValueState = Literal["value", "null", "absent", "unsupported"]


class SnapTradeCachedQueryParams(QueryParams):
    """Paging parameters; unknown or live/refresh parameters are refused."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    limit: int = Field(
        default=DEFAULT_LIMIT,
        ge=1,
        le=MAX_LIMIT,
        description="Rows per page.",
    )
    cursor: str | None = Field(
        default=None,
        description="Opaque cursor from the previous page's pagination.",
    )

    @model_validator(mode="before")
    @classmethod
    def _no_bypass(cls, values: Any) -> Any:
        if isinstance(values, dict):
            reader.reject_bypass(values)
        return values


class SnapTradeCachedAccountQueryParams(SnapTradeCachedQueryParams):
    """Parameters of a per-account resource read."""

    account_id: str = Field(description="Canonical account id (UUID).")


class SnapTradeCachedSnapshotQueryParams(SnapTradeCachedAccountQueryParams):
    """Parameters of a snapshot resource (positions, balances)."""

    as_of: datetime | None = Field(
        default=None,
        description="Timezone-qualified instant: the generation in force then.",
    )


class SnapTradeCachedData(Data):
    """Base row: every row is private/no-model with its source lineage."""

    privacy_classification: Literal["private_no_model"] = Field(
        default=ai_privacy.PRIVATE_NO_MODEL,
        description="Never sent to a model (PRD 15.3).",
    )
    source_lineage: list[str] = Field(
        default_factory=lambda: [PRIVATE_SOURCE],
        description="Sources this row was read from.",
    )


def annotate(envelope: dict[str, Any], model: type[Data]) -> AnnotatedResult:
    """Turn a read-API envelope into rows plus ``cache_state`` metadata.

    ``data`` stays ``None`` for ``miss``/``unsupported`` (never "0 rows") and
    ``[]`` only for a verified-empty generation.
    """
    data = envelope.get("data")
    if data is None:
        rows = None
    else:
        items = data if isinstance(data, list) else [data]
        rows = [model.model_validate(item) for item in items]
    return AnnotatedResult(result=rows, metadata=reader.metadata(envelope))

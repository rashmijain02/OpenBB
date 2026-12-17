"""DB-only read plumbing of the snaptrade_cached provider (#1562, FS-021).

Every fetcher reads the canonical ``openbb_portfolio`` store through the
FS-019 :class:`ReadService` over a ``pdp_reader`` connection
(``PDP_PORTFOLIO_DB_*`` only; privileges.md section 5). There is no upstream
client in this package and no fallback: a miss, a stale generation, an outage
or a missing setting answers with ``cache_state``/an error and never triggers a
SnapTrade, broker or FMP call (PRD 13.1 "do not copy", 13.6, FR-052).

``service_factory`` is the one seam (tests replace it with an in-memory
repository); it is resolved at call time.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable
from typing import Any

from openbb_core.app.model.abstract.error import OpenBBError
from portfolio_utils import ai_privacy
from portfolio_utils.portfolio_db.read_api.errors import (
    NotConfigured,
    ReadApiError,
    Unavailable,
)
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import (
    PRIVATE_SOURCE,
    ReadService,
)
from portfolio_utils.portfolio_db.read_api.settings import (
    ReaderConfigError,
    ReaderSettings,
)

#: The single owner the reader is bound to (D1). Same setting as the read API.
OWNER_ENV = "PDP_READ_API_OWNER_ID"
#: Query flags that would ask for a live/upstream read; always refused.
BYPASS_PARAMS = frozenset({"live", "refresh", "provider", "source", "upstream"})
CACHE_STATES = frozenset(
    {"hit", "stale", "verified-empty", "miss", "unsupported", "unavailable"}
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_META_KEYS = ("cache_state", "pagination", "meta", "warnings", "errors")


class SnapTradeCachedError(OpenBBError):
    """A read failed; fixed message, stable ``code``, ``cache_state`` hint.

    Messages come from :mod:`read_api.errors` (fixed strings), so they never
    carry identifiers, amounts, SQL, hosts or driver text.
    """

    def __init__(self, error: ReadApiError, cache_state: str | None) -> None:
        """Wrap a read-API error without its traceback or cause."""
        super().__init__(str(error))
        self.code = error.code
        self.retryable = error.retryable
        self.cache_state = cache_state


def default_service() -> ReadService:
    """Return a read service over a ``pdp_reader`` connection from the env."""
    try:
        settings = ReaderSettings.from_env()
    except ReaderConfigError:
        raise NotConfigured() from None
    return ReadService(PortfolioReadRepository(settings.connect, settings.database))


service_factory: Callable[[], ReadService] = default_service


def owner_id() -> str:
    """Return the configured owner id (a UUID) or raise ``NotConfigured``."""
    owner = os.environ.get(OWNER_ENV, "").strip()
    if not _UUID.fullmatch(owner):
        raise NotConfigured()
    return owner


def reject_bypass(params: dict[str, Any]) -> None:
    """Refuse any live/refresh/provider flag before a read starts."""
    flags = sorted(BYPASS_PARAMS.intersection(params))
    if flags:
        raise OpenBBError(
            f"snaptrade_cached is DB-only: {', '.join(flags)} is not supported"
        )


async def read(call: Callable[[ReadService, str], dict[str, Any]]) -> dict:
    """Run one read-service call off the event loop and return its envelope."""
    # Recorded even on a miss or an error: the caller asked for private data,
    # so anything it derives inherits the private/no-model lineage (FS-018).
    ai_privacy.observe([PRIVATE_SOURCE])

    def _run() -> dict[str, Any]:
        owner = owner_id()
        return call(service_factory(), owner)

    try:
        return await asyncio.to_thread(_run)
    except (NotConfigured, Unavailable) as exc:
        raise SnapTradeCachedError(exc, "unavailable") from None
    except ReadApiError as exc:
        raise SnapTradeCachedError(exc, None) from None


def metadata(envelope: dict[str, Any]) -> dict[str, Any]:
    """Return the envelope without ``data``, stamped private/no-model."""
    state = envelope.get("cache_state")
    if state is not None and state not in CACHE_STATES:
        raise SnapTradeCachedError(Unavailable(), "unavailable")
    out = {key: envelope.get(key) for key in _META_KEYS}
    out[ai_privacy.CLASSIFICATION_KEY] = ai_privacy.PRIVATE_NO_MODEL
    out[ai_privacy.LINEAGE_KEY] = [PRIVATE_SOURCE]
    return out

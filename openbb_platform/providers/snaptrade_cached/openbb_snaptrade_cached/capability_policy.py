"""Per-endpoint AI/model policy of snaptrade_cached (#1562, FS-021; PRD 15.3).

Every model this provider serves is Fidelity/SnapTrade financial data from
``openbb_portfolio`` and is **private/no-model**: never inventoried for MCP,
never retrievable by an agent or sent to a model. A model with no entry here
fails closed to the same policy. Exposure needs an explicit, reviewed entry
both here and in the MCP ``capability_policy.json`` (``private_providers`` and
the ``/api/v1/snaptrade_cached/`` deny rule).
"""

from __future__ import annotations

from dataclasses import dataclass

from portfolio_utils.ai_privacy import PRIVATE_NO_MODEL
from portfolio_utils.portfolio_db.read_api.service import PRIVATE_SOURCE

#: Route namespace reserved for this provider; denied for every MCP profile.
ROUTE_PREFIX = "/api/v1/snaptrade_cached/"


@dataclass(frozen=True)
class EndpointPolicy:
    """AI/model policy of one provider model."""

    model_policy: str = PRIVATE_NO_MODEL
    mcp_inventory: bool = False
    ai_retrieval: bool = False
    lineage: tuple[str, ...] = (PRIVATE_SOURCE,)


_PRIVATE = EndpointPolicy()

ENDPOINT_POLICIES: dict[str, EndpointPolicy] = {
    "SnapTradeCachedAccounts": _PRIVATE,
    "SnapTradeCachedPositions": _PRIVATE,
    "SnapTradeCachedBalances": _PRIVATE,
    "SnapTradeCachedActivities": _PRIVATE,
}


def policy_for(model: str) -> EndpointPolicy:
    """Return the model's policy; unknown models fail closed (private)."""
    return ENDPOINT_POLICIES.get(model, _PRIVATE)


def ai_allowed(model: str) -> bool:
    """Return True only when a reviewed policy admits the model to AI."""
    policy = policy_for(model)
    return (
        policy.model_policy != PRIVATE_NO_MODEL
        and policy.ai_retrieval
        and policy.mcp_inventory
    )

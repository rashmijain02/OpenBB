"""$0 cost guard for the SnapTrade worker adapter (FS-008, #1548, D8, PRD 16).

The owner's approved additional spend is **$0** (D8). This guard plugs into
:class:`~portfolio_utils.snaptrade.client.SnapTradeReadClient`'s ``guards``
hook, so it runs on the final :class:`PreparedRequest` immediately before the
request is signed. It is independent of the FS-007 allowlist (defence in
depth) and fails closed:

* every billable or plan-changing operation in the vendored OpenAPI snapshot
  (:data:`BILLABLE_OPERATIONS`: paid connection refresh, manual transaction
  sync, realtime recent-order reads, the balance-history add-on, Trade
  Detection subscriptions, user registration and realtime single-order
  reads whose price is unverified) is rejected by method and path, whatever
  operation id the request claims;
* any operation id that is not a known zero-cost read is rejected;
* the request's method and path must match its own operation's template, and
  its query may only carry that operation's documented parameters.

Configuration can only make the guard MORE restrictive (``also_block``).
There is no allow, budget or override parameter; approving spend is an owner
decision that needs a code change and review.

A rejection is logged with the operation id and a fixed reason code only,
never the path, account id or query.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .errors import BillableOperationDenied
from .operations import ALLOWLIST, PreparedRequest

logger = logging.getLogger("portfolio_utils.snaptrade")

__all__ = [
    "BILLABLE_OPERATIONS",
    "ZERO_COST_OPERATIONS",
    "BillableOperation",
    "CostGuard",
    "CostGuardDenied",
]


class CostGuardDenied(BillableOperationDenied):
    """The $0 cost guard vetoed the request before signing (D8)."""

    category = "cost_guard_denied"


@dataclass(frozen=True)
class BillableOperation:
    """One operation from the vendored spec that can cost money."""

    spec_op_id: str
    method: str
    path: str
    reason: str

    def matches(self, method: str, path: str) -> bool:
        """Return True when ``method`` + concrete ``path`` hit this template."""
        if method != self.method:
            return False
        pattern = re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(self.path))
        return re.fullmatch(pattern + r"/?", path, re.IGNORECASE) is not None


#: Billable / plan-changing operations from ``tests/snaptrade/fixtures/openapi``
#: (spec commit 444878fc). Reasons: ``manual_refresh`` (per-call charge),
#: ``manual_sync`` (per-connection manual sync charge), ``recent_orders``
#: (billable realtime recent orders), ``add_on`` (dashboard add-on),
#: ``plan_change`` (subscriptions, new billable users) and
#: ``realtime_unpriced`` (always-realtime reads whose cost is unverified).
BILLABLE_OPERATIONS: tuple[BillableOperation, ...] = (
    BillableOperation(
        "Connections_refreshBrokerageAuthorization",
        "POST",
        "/authorizations/{authorizationId}/refresh",
        "manual_refresh",
    ),
    BillableOperation(
        "Connections_syncBrokerageAuthorizationTransactions",
        "POST",
        "/authorizations/{authorizationId}/transactions/sync",
        "manual_sync",
    ),
    BillableOperation(
        "AccountInformation_getUserAccountRecentOrders",
        "GET",
        "/accounts/{accountId}/recentOrders",
        "recent_orders",
    ),
    BillableOperation(
        "AccountInformation_getUserAccountRecentOrdersV2",
        "GET",
        "/accounts/{accountId}/recentOrders/v2",
        "recent_orders",
    ),
    BillableOperation(
        "AccountInformation_getAllAccountRecentOrders",
        "GET",
        "/accounts/{accountId}/orders/recent",
        "recent_orders",
    ),
    BillableOperation(
        "AccountInformation_getAccountBalanceHistory",
        "GET",
        "/accounts/{accountId}/balanceHistory",
        "add_on",
    ),
    BillableOperation(
        "TradeDetection_addSubscription",
        "POST",
        "/snapTrade/tradeDetection/subscriptions",
        "plan_change",
    ),
    BillableOperation(
        "TradeDetection_cancelSubscription",
        "POST",
        "/snapTrade/tradeDetection/subscriptions/cancel",
        "plan_change",
    ),
    BillableOperation(
        "Authentication_registerSnapTradeUser",
        "POST",
        "/snapTrade/registerUser",
        "plan_change",
    ),
    BillableOperation(
        "AccountInformation_getUserAccountOrderDetail",
        "POST",
        "/accounts/{accountId}/orders/details",
        "realtime_unpriced",
    ),
    BillableOperation(
        "AccountInformation_getUserAccountOrderDetailV2",
        "GET",
        "/accounts/{accountId}/orders/details/v2/{brokerageOrderId}",
        "realtime_unpriced",
    ),
    BillableOperation(
        "AccountInformation_getAccountOrder",
        "GET",
        "/accounts/{accountId}/orders/{brokerageOrderId}",
        "realtime_unpriced",
    ),
)

#: Allowlisted reads known to cost $0 under the Personal key (D1, D8).
ZERO_COST_OPERATIONS: frozenset[str] = frozenset(ALLOWLIST)

# Coarse backstop for billable-looking paths that a future spec may add.
_BILLABLE_HINT = re.compile(
    r"/refresh/?$|/sync/?$|recentorders|/orders/recent|balancehistory|"
    r"subscriptions|registeruser",
    re.IGNORECASE,
)
_UNKNOWN = "unknown"


class CostGuard:  # pylint: disable=too-few-public-methods
    """Guard callable that vetoes any billable request before signing."""

    __slots__ = ("_allowed",)
    _allowed: frozenset[str]

    def __init__(self, *, also_block: Iterable[str] = ()) -> None:
        """Create the guard; ``also_block`` removes more zero-cost reads."""
        if isinstance(also_block, (str, bytes)):
            raise TypeError("also_block must be an iterable of operation ids")
        extra = frozenset(also_block)
        if not extra <= ZERO_COST_OPERATIONS:
            raise ValueError("also_block names an unknown operation id")
        object.__setattr__(self, "_allowed", ZERO_COST_OPERATIONS - extra)

    def __setattr__(self, name: str, value: Any) -> None:
        """Refuse mutation: the guard can never be loosened after creation."""
        raise AttributeError("CostGuard is immutable")

    def __repr__(self) -> str:
        """Return a repr with counts only."""
        return f"CostGuard(allowed={len(self._allowed)})"

    @property
    def allowed(self) -> frozenset[str]:
        """Return the operation ids this guard lets through."""
        return self._allowed

    def __call__(self, prepared: PreparedRequest) -> None:
        """Raise :class:`CostGuardDenied` unless the request is a $0 read."""
        op_id = prepared.op_id if isinstance(prepared.op_id, str) else ""
        method = prepared.method.upper() if isinstance(prepared.method, str) else ""
        path = prepared.path if isinstance(prepared.path, str) else ""
        # A literal zero-cost path (``/orders/all``) also fits a billable
        # template (``/orders/{brokerageOrderId}``); the spec routes it to the
        # zero-cost read, so only an exact allowlist match is exempt.
        exact_zero_cost = any(
            op.method == method and op.path_regex.match(path)
            for op in ALLOWLIST.values()
        )
        for billable in BILLABLE_OPERATIONS:
            if not exact_zero_cost and billable.matches(method, path):
                self._deny(billable.spec_op_id, billable.reason)
        known = op_id in ZERO_COST_OPERATIONS
        if _BILLABLE_HINT.search(path):
            self._deny(op_id if known else _UNKNOWN, "billable_path")
        if not known:
            self._deny(_UNKNOWN, "not_zero_cost")
        if op_id not in self._allowed:
            self._deny(op_id, "blocked_by_config")
        op = ALLOWLIST[op_id]
        if method != op.method or not op.path_regex.match(path):
            self._deny(op_id, "operation_mismatch")
        names = {name for name, _ in prepared.query}
        if not names <= set(op.query):
            self._deny(op_id, "unexpected_parameter")

    @staticmethod
    def _deny(op_id: str, reason: str) -> None:
        logger.warning("snaptrade cost guard blocked op=%s reason=%s", op_id, reason)
        raise CostGuardDenied("billable operation is blocked by the cost guard (D8)")

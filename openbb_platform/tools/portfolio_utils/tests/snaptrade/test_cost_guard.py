"""$0 cost guard (FS-008, #1548, D8, PRD 16).

The guard sits in the adapter's ``guards`` hook, so it runs on the final
prepared request immediately before signing. The tests forge prepared
requests for every billable operation in the vendored OpenAPI snapshot to
prove the guard itself blocks them, independent of the FS-007 allowlist.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import logging
import re

import pytest
from portfolio_utils.snaptrade import (
    ALLOWLIST,
    BillableOperationDenied,
    OperationDenied,
    PreparedRequest,
)
from portfolio_utils.snaptrade.cost_guard import (
    BILLABLE_OPERATIONS,
    CostGuard,
    CostGuardDenied,
)

from .adapter_support import ACCOUNT_ID, AUTH_ID, make_client
from .openapi_support import load_spec

_UUID_ACCOUNT = ACCOUNT_ID
_PARAM_RE = re.compile(r"\{([^}]+)\}")
_METHODS = ("get", "post", "put", "patch", "delete")
# Words in a spec operation's description or path that signal a cost:
# per-call charges, add-ons, paid refresh/sync, realtime recent orders,
# subscriptions and new billable users.
_COST_HINTS = re.compile(
    r"incurs an additional charge|add-on|/refresh\b|/sync\b|recentorders|"
    r"/orders/recent|subscriptions|registeruser",
    re.I,
)


def _spec_ops():
    spec = load_spec()
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method in _METHODS and isinstance(op, dict):
                yield method.upper(), path, op


def _concrete(path: str) -> str:
    return _PARAM_RE.sub(_UUID_ACCOUNT, path)


def _forged(method: str, path: str, op_id: str = "list_accounts") -> PreparedRequest:
    """Build a request that claims an allowlisted id but targets ``path``."""
    return PreparedRequest(op_id, method, _concrete(path), ())


def test_catalog_entries_exist_in_vendored_spec():
    spec_ids = {(m, p): op.get("operationId") for m, p, op in _spec_ops()}
    for billable in BILLABLE_OPERATIONS:
        key = (billable.method, billable.path)
        assert key in spec_ids, billable.spec_op_id
        assert spec_ids[key] == billable.spec_op_id


def test_every_cost_hinted_spec_operation_is_in_the_catalog():
    catalog = {b.spec_op_id for b in BILLABLE_OPERATIONS}
    # Listing existing subscriptions is a free read (still not allowlisted).
    free_reads = {"TradeDetection_listSubscriptions"}
    hinted = {
        op["operationId"]
        for _, path, op in _spec_ops()
        if _COST_HINTS.search(f"{path} {op.get('description', '')}")
    } - free_reads
    # Every operation whose description admits a charge must be blocked.
    assert hinted, "spec scan found nothing: the hint regex is broken"
    assert hinted <= catalog, sorted(hinted - catalog)


@pytest.mark.parametrize("billable", BILLABLE_OPERATIONS, ids=lambda b: b.spec_op_id)
def test_guard_blocks_every_billable_spec_operation(billable):
    guard = CostGuard()
    with pytest.raises(CostGuardDenied) as info:
        guard(_forged(billable.method, billable.path))
    assert isinstance(info.value, BillableOperationDenied)
    assert isinstance(info.value, OperationDenied)


@pytest.mark.parametrize("billable", BILLABLE_OPERATIONS, ids=lambda b: b.spec_op_id)
def test_guard_blocks_billable_path_with_trailing_slash_and_case(billable):
    guard = CostGuard()
    path = _concrete(billable.path)
    for variant in (path + "/", path.upper() if "/" in path else path):
        with pytest.raises(CostGuardDenied):
            guard(PreparedRequest("list_accounts", billable.method, variant, ()))


def test_known_billable_categories_are_covered():
    reasons = {b.reason for b in BILLABLE_OPERATIONS}
    assert {"manual_refresh", "recent_orders", "add_on", "plan_change"} <= reasons


@pytest.mark.parametrize("op_id", sorted(ALLOWLIST))
def test_guard_passes_every_zero_cost_read_with_its_own_path(op_id):
    op = ALLOWLIST[op_id]
    guard = CostGuard()
    guard(PreparedRequest(op_id, op.method, _concrete(op.path), ()))


def test_guard_rejects_unknown_op_id_fail_closed():
    with pytest.raises(CostGuardDenied):
        CostGuard()(PreparedRequest("brand_new_op", "GET", "/accounts", ()))


def test_guard_rejects_op_id_path_mismatch():
    forged = PreparedRequest(
        "list_accounts", "GET", f"/accounts/{ACCOUNT_ID}/positions/all", ()
    )
    with pytest.raises(CostGuardDenied):
        CostGuard()(forged)


def test_guard_rejects_unknown_query_parameter():
    forged = PreparedRequest("list_accounts", "GET", "/accounts", (("refresh", "1"),))
    with pytest.raises(CostGuardDenied):
        CostGuard()(forged)


def test_configuration_only_tightens():
    guard = CostGuard(also_block=("get_orders_all",))
    op = ALLOWLIST["get_orders_all"]
    with pytest.raises(CostGuardDenied):
        guard(PreparedRequest("get_orders_all", "GET", _concrete(op.path), ()))
    # Still blocks every billable op.
    for billable in BILLABLE_OPERATIONS:
        with pytest.raises(CostGuardDenied):
            guard(_forged(billable.method, billable.path))


def test_configuration_cannot_loosen():
    with pytest.raises(TypeError):
        CostGuard(allow=("Connections_refreshBrokerageAuthorization",))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        CostGuard(also_block=("not_a_real_op",))
    with pytest.raises(TypeError):
        CostGuard(also_block="get_orders_all")  # a bare string is ambiguous
    assert isinstance(BILLABLE_OPERATIONS, tuple)
    guard = CostGuard()
    with pytest.raises(AttributeError):
        guard.blocked = frozenset()  # type: ignore[misc]


def test_rejection_logged_with_op_id_only(caplog):
    billable = next(
        b
        for b in BILLABLE_OPERATIONS
        if b.spec_op_id == "Connections_refreshBrokerageAuthorization"
    )
    with caplog.at_level(
        logging.WARNING, logger="portfolio_utils.snaptrade"
    ), pytest.raises(CostGuardDenied) as info:
        CostGuard()(_forged(billable.method, billable.path))
    records = [r for r in caplog.records if "cost guard" in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "op=Connections_refreshBrokerageAuthorization" in message
    assert _UUID_ACCOUNT not in message
    assert "/authorizations" not in message
    assert records[0].args and all(
        isinstance(a, str) and "/" not in a for a in records[0].args
    )
    assert _UUID_ACCOUNT not in str(info.value)
    assert "/" not in str(info.value)


def test_guard_runs_in_client_hook_before_any_send():
    client, transport = make_client(guards=[CostGuard(also_block=("list_accounts",))])
    with pytest.raises(CostGuardDenied):
        client.list_accounts()
    assert transport.calls == []


def test_client_blocks_billable_calls_before_network():
    client, transport = make_client(guards=[CostGuard()])
    for billable in BILLABLE_OPERATIONS:
        with pytest.raises(OperationDenied):
            client.call(billable.spec_op_id)
    assert transport.calls == []


def test_guard_allows_normal_client_read():
    client, transport = make_client(guards=[CostGuard()])
    client.get_connection(AUTH_ID)
    assert len(transport.calls) == 1

"""Owner routes for auto-publish policy versions (FS-037, #1578).

PRD FR-034, US-05, AT-16, D4. Automatic publication is off by default: no
policy exists until the owner creates one here, and creating one is refused
unless ``PDP_AUTO_PUBLISH_ENABLED=1`` (the owner's G4 gate, #1581).

Routes (behind the app's widget-token gate)::

    GET  /advisor/connectors/snaptrade/auto-publish-policies
    POST /connectors/snaptrade/auto-publish-policies          (create a version)
    POST /connectors/snaptrade/auto-publish-policies/revoke   (revoke)

Both POSTs need the owner session cookie and its ``X-CSRF-Token``
(:mod:`.owner_auth`); the owner is the session's. The GET only reads policy
ids, scope (internal account ids and resources), state and versions, never a
financial value. Every path is restricted for every MCP profile in
``capability_policy.json`` (deny-for-AI). Storage:
:class:`portfolio_utils.portfolio_db.policy.owner_policies.MySqlAutoPublishPolicyStore`
as ``pdp_owner_control``; without its settings the routes answer 503.
Logs carry codes, counts and error classes only.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request

from portfolio_utils.portfolio_db.policy import (
    auto_publish as ap,
    owner_policies as op,
)
from portfolio_utils.portfolio_db.wire_contract import (
    NOT_CONFIGURED_503,
    UNAVAILABLE_503,
)

from . import owner_auth

LOG = logging.getLogger("portfolio_utils.import_wizard.auto_publish_routes")

PROVIDER = "snaptrade"
LIST_PATH = "/advisor/connectors/snaptrade/auto-publish-policies"
CREATE_PATH = "/connectors/snaptrade/auto-publish-policies"
REVOKE_PATH = "/connectors/snaptrade/auto-publish-policies/revoke"
LIST_ROUTE = "/advisor/connectors/{provider}/auto-publish-policies"
CREATE_ROUTE = "/connectors/{provider}/auto-publish-policies"
REVOKE_ROUTE = "/connectors/{provider}/auto-publish-policies/revoke"
BODY_LIMIT = 8192


class PolicyStore(Protocol):
    """Owner policy storage."""

    def list(self, owner_id: str) -> dict[str, Any]:
        """Return the current epoch and the owner's auto rows."""

    def create(self, req: op.CreateRequest) -> op.PolicyChange:
        """Create and commit one policy version."""

    def revoke(self, owner_id: str, version: int | None) -> op.PolicyChange:
        """Revoke one version (``None``: all) and commit."""


def default_store() -> PolicyStore | None:
    """Return the MySQL store only when its own settings exist."""
    if os.environ.get(f"{op.ENV_PREFIX}USER", "").strip():
        return op.MySqlAutoPublishPolicyStore()
    return None


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > BODY_LIMIT:
        raise HTTPException(413, {"message": "request too large"})
    try:
        body = json.loads(raw or b"{}")
    except ValueError as exc:
        raise HTTPException(400, {"message": "invalid JSON"}) from exc
    if not isinstance(body, dict):
        raise HTTPException(400, {"message": "invalid JSON"})
    return body


def _refused(code: str) -> HTTPException:
    return HTTPException(409, {"message": "policy change refused", "reason": code})


def _unavailable(exc: Exception) -> HTTPException:
    LOG.warning("auto publish policies: store failed (%s)", type(exc).__name__)
    return HTTPException(
        503, {"message": "policy store unavailable; nothing changed", **UNAVAILABLE_503}
    )


def _strings(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(422, {"message": f"{field} must be a list of strings"})
    return tuple(value)


def _create_request(owner: str, body: dict[str, Any]) -> op.CreateRequest:
    kw: dict[str, Any] = {
        "owner_id": owner,
        "accounts": _strings(body.get("accounts"), "accounts"),
        "resources": _strings(body.get("resources"), "resources"),
        "expected_epoch": body.get("expected_epoch"),
        "include_source_cancellations": body.get("include_source_cancellations", False),
    }
    if not isinstance(kw["include_source_cancellations"], bool):
        raise HTTPException(
            422, {"message": "include_source_cancellations must be true or false"}
        )
    for name in ("pause_at_rows", "pause_at_corrections"):
        if name in body:
            kw[name] = body[name]
    return op.CreateRequest(**kw)


def register(
    app: FastAPI,
    get_store: Callable[[], PolicyStore | None],
    sessions: owner_auth.OwnerSessions,
) -> None:
    """Add the read-only list and the owner-gated create and revoke routes."""

    def checked(provider: str) -> None:
        if provider != PROVIDER:
            raise HTTPException(404, {"message": "unknown connector"})

    def store_or_503() -> PolicyStore:
        store = get_store()
        if store is None:
            raise HTTPException(
                503,
                {
                    "message": "auto-publish policies not configured",
                    **NOT_CONFIGURED_503,
                },
            )
        return store

    @app.get(LIST_ROUTE)
    def policies(provider: str) -> dict[str, Any]:
        checked(provider)
        store = store_or_503()
        try:
            out = store.list(owner_auth.configured_owner_id())
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc
        return {"enabled": ap.enabled(), **out}

    @app.post(CREATE_ROUTE)
    async def create(provider: str, request: Request) -> dict[str, Any]:
        # Owner session + CSRF first: nothing is read before authority is shown.
        who = owner_auth.require_owner(request, sessions)
        checked(provider)
        if not ap.enabled():
            LOG.info("auto publish policies: create refused (disabled)")
            raise _refused("auto_publish_disabled")
        req = _create_request(who, await _body(request))
        try:
            op.validate(req)
        except op.PolicyRefused as exc:
            raise HTTPException(
                422, {"message": "invalid policy request", "reason": exc.code}
            ) from exc
        store = store_or_503()
        try:
            change = store.create(req)
        except op.PolicyRefused as exc:
            LOG.info("auto publish policies: create refused (%s)", exc.code)
            raise _refused(exc.code) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc
        return {
            "message": "auto-publish policy version created",
            "version": change.policy_epoch,
            "policy_epoch": change.policy_epoch,
            "rows": len(change.policy_ids),
            "superseded": change.ended,
        }

    @app.post(REVOKE_ROUTE)
    async def revoke(provider: str, request: Request) -> dict[str, Any]:
        who = owner_auth.require_owner(request, sessions)
        checked(provider)
        body = await _body(request)
        version = body.get("version")
        revoke_all = body.get("all") is True
        if revoke_all == (version is not None):
            raise HTTPException(422, {"message": "send either version or all=true"})
        if not revoke_all and (
            isinstance(version, bool) or not isinstance(version, int) or version < 0
        ):
            raise HTTPException(422, {"message": "version must be an integer"})
        store = store_or_503()
        try:
            change = store.revoke(who, None if revoke_all else version)
        except op.PolicyRefused as exc:
            LOG.info("auto publish policies: revoke refused (%s)", exc.code)
            raise _refused(exc.code) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc
        return {
            "message": "auto-publish policy revoked",
            "policy_epoch": change.policy_epoch,
            "ended": change.ended,
        }

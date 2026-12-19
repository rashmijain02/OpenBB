"""Owner route for the pointer rollback (#1640, PRD 21 step 3).

Routes (behind the app's bearer-token gate)::

    GET  /owner/pointer-rollback?account_id=<id>&resource=positions|balances
    POST /owner/pointer-rollback
    GET  /owner/pointer-rollback/accounts

The accounts GET (#1716) is the owner controls page's account picker: it needs
the owner session cookie AND its ``X-CSRF-Token`` (stricter than the chain
GET) and returns only the session owner's accounts that have a chain, as
``account_id`` plus a masked ``label`` (masked again here, so a stored label
with more than four digits never leaves the route).

The GET needs the owner session cookie (no CSRF token: it changes nothing)
and lists one account/resource chain (generation ids and numbers, dates,
source kinds, receipt states, completeness and row counts; never an amount)
and its earlier rollback decisions, so the owner can pick a target and see the
effective generation id to send back; the newest earlier committed
non-SnapTrade generation carries ``suggested: true`` (a hint, not a limit).
The POST needs the owner session cookie
and its ``X-CSRF-Token`` (:mod:`.owner_auth`); the owner is the session's, and
the body names ``account_id``, ``resource``, ``to_generation_id``,
``expected_current_generation_id`` (optimistic check) and a ``reason``;
``dry_run: true`` runs every check and writes nothing. Storage:
:class:`portfolio_utils.portfolio_db.publish.pointer_rollback.MySqlPointerRollbackStore`
as ``pdp_pointer_rollback``; without its settings both routes answer 503.

Every path is restricted for every MCP profile in ``capability_policy.json``
(``deny-snaptrade-connector-panel``, explicit paths plus the ``/owner/``
prefix): no agent can list or move a pointer. Logs carry codes and ids only,
never the reason text. The reason is checked as text, then only
``sha256:<hex>`` of its normalised form is passed to the store and kept in the
decision's ``reason`` column, the same value the operator CLI stores for the
same reason file (#1714).
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from portfolio_utils.portfolio_db.operator_auth import Refused, reason_text_digest
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr
from portfolio_utils.portfolio_db.wire_contract import (
    NOT_CONFIGURED_503,
    UNAVAILABLE_503,
)

from . import owner_auth
from .masking import mask_label_in_place

LOG = logging.getLogger("portfolio_utils.import_wizard.pointer_rollback_routes")

PATH = "/owner/pointer-rollback"
ACCOUNTS_PATH = PATH + "/accounts"
BODY_LIMIT = 4096
_FIELDS = (
    "account_id",
    "resource",
    "to_generation_id",
    "expected_current_generation_id",
    "reason",
)


class RollbackStore(Protocol):
    """Pointer rollback storage."""

    def list(self, owner_id: str, account_id: str, resource: str) -> dict[str, Any]:
        """Return the chain and its decisions."""

    def rollback(self, req: pr.RollbackRequest, *, apply: bool) -> pr.RollbackResult:
        """Check and (``apply``) move the pointer."""

    def accounts(self, owner_id: str) -> list[dict[str, Any]]:
        """Return the owner's accounts with a chain (id and masked label)."""


def default_store() -> RollbackStore | None:
    """Return the MySQL store only when its own settings exist."""
    return pr.store_from_env()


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


def _unavailable(exc: Exception) -> HTTPException:
    LOG.warning("pointer rollback: store failed (%s)", type(exc).__name__)
    return HTTPException(
        503,
        {"message": "rollback store unavailable; nothing changed", **UNAVAILABLE_503},
    )


def _request(owner: str, body: dict[str, Any]) -> pr.RollbackRequest:
    values = {}
    for name in _FIELDS:
        value = body.get(name)
        if not isinstance(value, str):
            raise HTTPException(422, {"message": f"{name} must be a string"})
        values[name] = value
    req = pr.RollbackRequest(owner_id=owner, channel="owner_session", **values)
    try:
        pr.validate(req)
        # hash only, like the operator CLI's --reason-file (#1714)
        digest = reason_text_digest(req.reason)
    except (pr.RollbackRefused, Refused) as exc:
        raise HTTPException(
            422, {"message": "invalid rollback request", "reason": exc.code}
        ) from exc
    return dataclasses.replace(req, reason=f"sha256:{digest}")


def register(
    app: FastAPI,
    get_store: Callable[[], RollbackStore | None],
    sessions: owner_auth.OwnerSessions,
) -> None:
    """Add the read-only chain listing and the owner-gated rollback."""

    def store_or_503() -> RollbackStore:
        store = get_store()
        if store is None:
            raise HTTPException(
                503,
                {"message": "pointer rollback not configured", **NOT_CONFIGURED_503},
            )
        return store

    @app.get(PATH)
    def chain(
        request: Request, account_id: str = "", resource: str = ""
    ) -> dict[str, Any]:
        # Owner session first (read-only, so no CSRF): nothing is read before it.
        owner = owner_auth.require_owner_session(request, sessions)
        store = store_or_503()
        try:
            return store.list(owner, account_id.strip(), resource.strip())
        except pr.RollbackRefused as exc:
            raise HTTPException(
                422, {"message": "invalid chain request", "reason": exc.code}
            ) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc

    @app.post(PATH)
    async def rollback(request: Request) -> dict[str, Any]:
        # Owner session + CSRF first: nothing is read before authority is shown.
        who = owner_auth.require_owner(request, sessions)
        body = await _body(request)
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise HTTPException(422, {"message": "dry_run must be true or false"})
        req = _request(who, body)
        store = store_or_503()
        try:
            result = store.rollback(req, apply=not dry_run)
        except pr.RollbackRefused as exc:
            LOG.info("pointer rollback refused (%s)", exc.code)
            raise HTTPException(
                409, {"message": "rollback refused", "reason": exc.code}
            ) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc
        return {
            "message": (
                "pointer rolled back"
                if result.applied
                else "rollback checked (dry run)"
            ),
            **result.as_dict(),
        }

    @app.get(ACCOUNTS_PATH)
    def accounts(request: Request) -> JSONResponse:
        # Owner session + CSRF first: nothing is read before authority is shown.
        owner = owner_auth.require_owner(request, sessions)
        store = store_or_503()
        try:
            rows = store.accounts(owner)
        except pr.RollbackRefused as exc:
            raise HTTPException(
                422, {"message": "invalid accounts request", "reason": exc.code}
            ) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise _unavailable(exc) from exc
        body = {
            "accounts": [
                {
                    "account_id": str(r["account_id"]),
                    "label": mask_label_in_place(str(r.get("label") or "")) or "",
                }
                for r in rows
            ]
        }
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

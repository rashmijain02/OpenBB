"""Owner route for the sweep classification (#1634).

Route (behind the app's bearer-token gate)::

    POST /owner/sweep-classification

Needs the owner session cookie AND its ``X-CSRF-Token`` (:mod:`.owner_auth`);
the owner is the session's, never the body's. The body names ``account_id``,
``instrument_id`` (canonical ids), ``counted_in_cash`` (``yes``: already
inside the account's cash balance; ``no``: a separate holding;
``unresolved``: withdraw an earlier classification) and ``effective_from``
(``YYYY-MM-DD``, a market day). ``dry_run: true`` runs every check and writes
nothing. The answer carries the decision id and hash only, never an amount.

Storage: :class:`portfolio_utils.portfolio_db.sweep_classification.MySqlSweepClassificationStore`
as ``pdp_owner_control``; without its settings the route answers 503. The path
is restricted for every MCP profile in ``capability_policy.json``
(``deny-snaptrade-connector-panel``, explicit path plus the ``/owner/``
prefix): no agent can classify a sweep. Logs carry codes only.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request

from portfolio_utils.portfolio_db import sweep_classification as sc
from portfolio_utils.portfolio_db.wire_contract import (
    NOT_CONFIGURED_503,
    UNAVAILABLE_503,
)

from . import owner_auth

LOG = logging.getLogger("portfolio_utils.import_wizard.sweep_classification_routes")

PATH = "/owner/sweep-classification"
BODY_LIMIT = 2048
_FIELDS = ("account_id", "instrument_id", "counted_in_cash", "effective_from")


class SweepStore(Protocol):  # pylint: disable=too-few-public-methods
    """Sweep classification storage."""

    def record(
        self, req: sc.ClassificationRequest, *, apply: bool
    ) -> sc.ClassificationResult:
        """Check and (``apply``) record one classification."""


def default_store() -> SweepStore | None:
    """Return the MySQL store only when its own settings exist."""
    if os.environ.get(f"{sc.ENV_PREFIX}USER", "").strip():
        return sc.MySqlSweepClassificationStore()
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


def _request(owner: str, body: dict[str, Any]) -> sc.ClassificationRequest:
    if not all(isinstance(body.get(f), str) for f in _FIELDS):
        raise HTTPException(422, {"message": f"send {', '.join(_FIELDS)} as strings"})
    try:
        day = date.fromisoformat(body["effective_from"])
    except ValueError as exc:
        raise HTTPException(
            422, {"message": "effective_from must be YYYY-MM-DD"}
        ) from exc
    req = sc.ClassificationRequest(
        owner_id=owner,
        account_id=body["account_id"],
        instrument_id=body["instrument_id"],
        counted_in_cash=body["counted_in_cash"],
        effective_from=day,
    )
    try:
        sc.validate(req)
    except sc.ClassificationRefused as exc:
        raise HTTPException(
            422, {"message": "invalid classification", "reason": exc.code}
        ) from exc
    return req


def register(
    app: FastAPI,
    get_store: Callable[[], SweepStore | None],
    sessions: owner_auth.OwnerSessions,
) -> None:
    """Add the owner-gated classification route."""

    @app.post(PATH)
    async def classify(request: Request) -> dict[str, Any]:
        # Owner session + CSRF first: nothing is read before authority is shown.
        who = owner_auth.require_owner(request, sessions)
        body = await _body(request)
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise HTTPException(422, {"message": "dry_run must be true or false"})
        req = _request(who, body)
        store = get_store()
        if store is None:
            raise HTTPException(
                503,
                {
                    "message": "sweep classification not configured",
                    **NOT_CONFIGURED_503,
                },
            )
        try:
            result = store.record(req, apply=not dry_run)
        except sc.ClassificationRefused as exc:
            LOG.info("sweep classification refused (%s)", exc.code)
            raise HTTPException(
                409, {"message": "classification refused", "reason": exc.code}
            ) from exc
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning("sweep classification: store failed (%s)", type(exc).__name__)
            raise HTTPException(
                503,
                {"message": "store unavailable; nothing changed", **UNAVAILABLE_503},
            ) from exc
        return {
            "message": (
                "sweep classification recorded"
                if result.applied
                else "dry run: nothing recorded"
            ),
            "id": result.id,
            "decision_sha256": result.decision_sha256,
            "applied": result.applied,
            "counted_in_cash": req.counted_in_cash,
            "effective_from": req.effective_from.isoformat(),
        }

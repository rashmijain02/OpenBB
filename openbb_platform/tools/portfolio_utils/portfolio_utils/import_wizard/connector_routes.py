"""Connector control routes on the import wizard (FS-017 #1558).

Every path sits behind the app's widget-token gate. Mutating routes also need
an owner session and its CSRF token (:mod:`.owner_auth`); the owner is the
session's, never one named in the request body.

* ``POST /owner/session``                      open an owner session
* ``POST /owner/session/end``                  close it (owner + CSRF)
* ``POST /connectors/{provider}/consent``      record consent (owner + CSRF)
* ``POST /connectors/{provider}/consent/revoke``
* ``POST /connectors/{provider}/pause`` / ``/resume``
* ``POST /connectors/{provider}/disconnect``   local disconnect (FS-038 #1579);
  body ``{"confirm": "disconnect"}``. Local only: it never calls SnapTrade,
  and the answer says that Fidelity access and SnapTrade data are untouched
* ``POST /connectors/{provider}/reconnect``    to ``verifying``; optional body
  ``{"secret_ref": "<secret-store name>"}`` (required after a disconnect)
* ``GET  /connectors/{provider}/lifecycle``    owner-visible text for the four
  distinct outcomes (pause, local disconnect, upstream revoke, vendor erase)
* ``POST /connectors/{provider}/erasure/preview``  local erasure preview (FS-039
  #1580): affected accounts (masked), evidence, derived outputs, backups and
  what is preserved, its ``preview_sha256`` and a 10-minute confirm token
* ``POST /connectors/{provider}/erasure/confirm``  separate confirmation; body
  ``{"preview_sha256", "confirm_token", "confirm": "erase"}``. Local only; the
  binding must be disconnected first. 503 when no eraser is configured
* ``POST /connectors/{provider}/sync-jobs``    enqueue only: 202 with a job id,
  never a fetch and never financial data; a blocked gate answers 409 with the
  reason class
* ``GET  /connectors/{provider}/status``       D5 operational allowlist
* ``GET  /connectors/{provider}/sync-jobs/{job_id}``  job state only

These routes are not MCP-inventoried (the MCP capability inventory composes the
portfolio app, not the import wizard); ``capability_policy.json`` still denies
``/connectors/`` (and names the erasure routes) for every AI profile, and the
erasure service refuses any actor but the owner session.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from portfolio_utils.portfolio_db.connector_control import (
    LIFECYCLE_TEXT,
    PROVIDERS,
    ConnectorControl,
    ControlError,
    InMemoryControlRepository,
    InMemoryJobQueue,
    SyncBlocked,
)
from portfolio_utils.portfolio_db.erasure import ErasureRefused, ErasureService
from portfolio_utils.portfolio_db.erasure_ledger import LedgerError, ledger_from_env
from portfolio_utils.portfolio_db.wire_contract import NOT_CONFIGURED_503

from . import owner_auth

BODY_LIMIT = 8192


def build_control() -> ConnectorControl:
    """Return the default control plane.

    ``IMPORT_WIZARD_CONTROL_STORE=mysql`` uses the ``openbb_portfolio``
    repository; anything else keeps consent in memory (empty after a restart,
    so everything is blocked again). Jobs stay in an in-process queue until the
    mirror's ``source_sync_runs`` queue (FS-010/FS-024) lands.
    """
    if os.environ.get("IMPORT_WIZARD_CONTROL_STORE", "").strip().lower() == "mysql":
        # pylint: disable=import-outside-toplevel
        from portfolio_utils.portfolio_db.connector_control_mysql import (  # noqa: PLC0415
            MySqlControlRepository,
        )

        return ConnectorControl(MySqlControlRepository(), InMemoryJobQueue())
    return ConnectorControl(InMemoryControlRepository(), InMemoryJobQueue())


def build_erasure(control: ConnectorControl) -> ErasureService | None:
    """Return the erasure service, or ``None`` (routes answer 503).

    Needs the ``pdp_eraser`` settings (``PDP_ERASER_DB_*``) and a readable,
    intact tombstone ledger (``PDP_ERASURE_LEDGER``); it is never built from
    the in-memory control store.
    """
    # pylint: disable=import-outside-toplevel
    from portfolio_utils.portfolio_db.connector_control_mysql import (  # noqa: PLC0415
        MySqlControlRepository,
    )
    from portfolio_utils.portfolio_db.erasure_mysql import (  # noqa: PLC0415
        erasure_store_from_env,
    )

    if not isinstance(control.repo, MySqlControlRepository):
        # the MySQL store's tombstones live in the DB the control plane reads;
        # an in-memory control store would never see them (fence open)
        return None
    try:
        ledger = ledger_from_env()
        ledger.entries()
    except LedgerError:
        return None
    # the store re-reads the ledger under the anchor lock (#1637)
    store = erasure_store_from_env(ledger)
    if store is None:
        return None
    return ErasureService(control, store, ledger)


def _erasure_error(exc: ErasureRefused) -> HTTPException:
    code = {"forbidden": 403, "invalid": 422}.get(exc.kind, 409)
    return HTTPException(code, {"message": str(exc), "reason": exc.reason})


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


def _provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise HTTPException(404, {"message": "unknown connector"})
    return provider


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(422, {"message": "resources must be a list of names"})
    return value


def _control_error(exc: ControlError) -> HTTPException:
    if isinstance(exc, SyncBlocked):
        return HTTPException(
            409, {"message": "sync blocked", "blocked_reason": exc.reason}
        )
    return HTTPException(409 if exc.kind == "conflict" else 422, {"message": str(exc)})


def register(
    app: FastAPI,
    get_control: Callable[[], ConnectorControl],
    sessions: owner_auth.OwnerSessions,
    widget_token: Callable[[], str],
    get_erasure: Callable[[], ErasureService | None] | None = None,
) -> None:
    """Add the owner session and connector control routes."""

    def owner(request: Request) -> str:
        return owner_auth.require_owner(request, sessions)

    owner_auth.log_startup_check(widget_token())

    @app.post("/owner/session")
    async def open_session(request: Request) -> JSONResponse:
        # Every await happens before the login critical section: the lock
        # check, the secret check and the failure record run back to back.
        source = await run_in_threadpool(owner_auth.client_key, request)
        body = await _body(request)
        secret = body.get("secret")
        given = secret if isinstance(secret, str) else ""
        try:
            sessions.attempt_login(
                source, lambda: owner_auth.check_login(given, widget_token())
            )
        except owner_auth.LoginLocked as exc:
            raise HTTPException(
                429, {"message": "too many attempts; try later"}
            ) from exc
        sid, csrf = sessions.create(owner_auth.configured_owner_id())
        res = JSONResponse({"message": "owner session open", "csrf_token": csrf})
        res.set_cookie(
            owner_auth.COOKIE_NAME,
            sid,
            max_age=sessions.ttl,
            httponly=True,
            secure=owner_auth.cookie_secure(),
            samesite="strict",
            path=owner_auth.cookie_path(),
        )
        return res

    @app.post("/owner/session/end")
    def end_session(request: Request) -> JSONResponse:
        owner(request)
        sessions.end(request.cookies.get(owner_auth.COOKIE_NAME, ""))
        res = JSONResponse({"message": "owner session closed"})
        res.delete_cookie(
            owner_auth.COOKIE_NAME,
            path=owner_auth.cookie_path(),
            secure=owner_auth.cookie_secure(),
            httponly=True,
            samesite="strict",
        )
        return res

    def change(
        request: Request, provider: str, action: Callable[[str, str], int]
    ) -> dict[str, Any]:
        who = owner(request)
        try:
            epoch = action(who, _provider(provider))
        except ControlError as exc:
            raise _control_error(exc) from exc
        return {"message": "policy updated", "policy_epoch": epoch}

    @app.post("/connectors/{provider}/consent")
    async def approve(provider: str, request: Request) -> dict[str, Any]:
        owner(request)
        body = await _body(request)
        resources = _strings(body.get("resources"))
        version = body.get("policy_version")
        gate_ref = body.get("gate_ref")
        if not isinstance(version, str) or not (
            gate_ref is None or isinstance(gate_ref, str)
        ):
            raise HTTPException(422, {"message": "invalid consent request"})
        return change(
            request,
            provider,
            lambda who, prov: get_control().approve_consent(
                who, prov, version, resources, gate_ref
            ),
        )

    @app.post("/connectors/{provider}/consent/revoke")
    def revoke(provider: str, request: Request) -> dict[str, Any]:
        return change(request, provider, get_control().revoke_consent)

    @app.post("/connectors/{provider}/pause")
    def pause(provider: str, request: Request) -> dict[str, Any]:
        return change(request, provider, get_control().pause)

    @app.post("/connectors/{provider}/resume")
    def resume(provider: str, request: Request) -> dict[str, Any]:
        return change(request, provider, get_control().resume)

    @app.post("/connectors/{provider}/disconnect")
    async def disconnect(provider: str, request: Request) -> dict[str, Any]:
        owner(request)
        body = await _body(request)
        confirm = body.get("confirm")
        if not isinstance(confirm, str):
            raise HTTPException(422, {"message": "confirm the disconnect"})
        out = change(
            request,
            provider,
            lambda who, prov: get_control().disconnect(who, prov, confirm),
        )
        return {
            **out,
            "connection_state": "disconnected",
            "upstream_revoked": False,
            "vendor_data_erased": False,
            "notice": LIFECYCLE_TEXT["local_disconnect"]["effect"],
        }

    @app.post("/connectors/{provider}/reconnect")
    async def reconnect(provider: str, request: Request) -> dict[str, Any]:
        owner(request)
        body = await _body(request)
        ref = body.get("secret_ref")
        if ref is not None and not isinstance(ref, str):
            raise HTTPException(422, {"message": "invalid secret reference"})
        out = change(
            request,
            provider,
            lambda who, prov: get_control().reconnect(who, prov, ref),
        )
        return {**out, "connection_state": "verifying"}

    @app.get("/connectors/{provider}/lifecycle")
    def lifecycle(provider: str) -> dict[str, Any]:
        _provider(provider)
        return LIFECYCLE_TEXT

    def erasure() -> ErasureService:
        svc = get_erasure() if get_erasure is not None else None
        if svc is None:
            raise HTTPException(
                503,
                {"message": "local erasure is not configured", **NOT_CONFIGURED_503},
            )
        return svc

    @app.post("/connectors/{provider}/erasure/preview")
    def erasure_preview(provider: str, request: Request) -> dict[str, Any]:
        who = owner(request)  # owner session + CSRF; the actor is always "owner"
        prov = _provider(provider)
        try:
            return erasure().preview(who, prov, actor="owner")
        except ErasureRefused as exc:
            raise _erasure_error(exc) from exc

    @app.post("/connectors/{provider}/erasure/confirm")
    async def erasure_confirm(provider: str, request: Request) -> dict[str, Any]:
        who = owner(request)
        body = await _body(request)
        digest, token, word = (
            body.get("preview_sha256"),
            body.get("confirm_token"),
            body.get("confirm"),
        )
        if not all(isinstance(v, str) for v in (digest, token, word)):
            raise HTTPException(422, {"message": "confirm the erasure preview"})
        prov = _provider(provider)
        try:
            return erasure().confirm(who, prov, "owner", digest, token, word)
        except ErasureRefused as exc:
            raise _erasure_error(exc) from exc

    @app.post("/connectors/{provider}/sync-jobs", status_code=202)
    async def sync_jobs(provider: str, request: Request) -> dict[str, Any]:
        who = owner(request)
        body = await _body(request)
        resources = _strings(body.get("resources"))
        try:
            job = get_control().request_sync(who, _provider(provider), resources)
        except ControlError as exc:
            raise _control_error(exc) from exc
        return {"message": "sync queued", "job_id": job.job_id, "state": job.state}

    @app.get("/connectors/{provider}/status")
    def status(provider: str) -> dict[str, Any]:
        return get_control().status(
            owner_auth.configured_owner_id(), _provider(provider)
        )

    @app.get("/connectors/{provider}/sync-jobs/{job_id}")
    def job(provider: str, job_id: str) -> dict[str, Any]:
        _provider(provider)
        found = get_control().job_status(owner_auth.configured_owner_id(), job_id)
        if found is None:
            raise HTTPException(404, {"message": "unknown job"})
        return found

"""Token-gated routes and widgets for report export (#1516, AC-25 part b).

Registered on the import-wizard app, whose token middleware covers every path
except /health, /widgets.json and /apps.json: these answer 403 without or with
a wrong token and 503 when no token is configured.

* ``GET  /advisor/reports/preview``            ``adv_rep_preview`` (read-only)
* ``GET  /advisor/reports/exports``            ``adv_rep_approvals`` (the queue)
* ``POST /advisor/reports/exports/request``    queue an export of a report run
* ``POST /advisor/reports/exports/approve``    one-time approval; writes the file
* ``GET  /advisor/reports/exports/download``   approved, unexpired exports only

The preview and the export read the advisor views through this app's own GET
routes (:func:`view_fetcher`), so their values are exactly what the widgets
show, masked again by ``report_exports``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.routing import Match

from . import report_exports as rx
from .reports import report_rows
from .service import Wizard

EXPORT_REPORT_PARAM = {
    "paramName": "report_id",
    "label": "Report",
    "type": "endpoint",
    "optionsEndpoint": "options/export_reports",
    "value": "",
    "description": "Generated report to preview.",
}
STATE_PARAM = {
    "paramName": "state",
    "label": "State",
    "type": "text",
    "value": "pending",
    "options": [{"label": s.capitalize(), "value": s} for s in rx.STATES],
    "description": "Exports in this state (default: pending approval).",
}


def _col(field: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, **kw}


EXPORT_WIDGETS: dict[str, dict[str, Any]] = {
    "adv_rep_preview": {
        "name": "Export Preview",
        "description": "What an export of a generated report would contain and "
        "for whom: recipient, sections, fields and a few masked rows read now "
        "from the advisor views. Nothing is stored; approval is a separate, "
        "one-time step.",
        "type": "markdown",
        "endpoint": "advisor/reports/preview",
        # It shows rows read now from the advisor views, values included; with
        # a canonical source on they are private/no-model (#1573, D5).
        "disableRetrievalForCopilot": True,
        "gridData": {"w": 24, "h": 10},
        "refetchInterval": 60000,
        "category": "Advisor",
        "subCategory": "Reports",
        "params": [EXPORT_REPORT_PARAM],
    },
    "adv_rep_approvals": {
        "name": "Approval Queue",
        "description": "Report exports waiting for a one-time owner approval: "
        "report, recipient, format and unresolved inputs. Approved files are "
        "deleted 30 days after approval.",
        "type": "table",
        "endpoint": "advisor/reports/exports",
        "gridData": {"w": 16, "h": 10},
        "refetchInterval": 60000,
        "category": "Advisor",
        "subCategory": "Reports",
        "params": [STATE_PARAM],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("export_id", "Export ID", pinned="left", width=170),
                    _col("title", "Report", width=260),
                    _col("recipient", "Recipient"),
                    _col("format", "Format"),
                    _col("unresolved", "Unresolved inputs", cellDataType="number"),
                    _col("requested", "Requested (UTC)"),
                    _col("approved", "Approved (UTC)"),
                    _col("role", "Approved by"),
                    _col("expires", "Deleted after (UTC)"),
                    _col("state", "State"),
                ],
            }
        },
    },
}


class ExportRequest(BaseModel):
    """Queue an export of a generated report."""

    report_id: str
    format: str = "csv"


class ExportApproval(BaseModel):
    """Approve one pending export (one-time)."""

    export_id: str
    role: str = "owner"
    # the preview's lineage id; required when the export reads canonical data
    lineage_id: str = ""


def view_fetcher(app: FastAPI) -> rx.Fetch:
    """Call this app's own GET view for ``endpoint`` with ``params`` in process.

    Only plain (sync) GET routes are called; path parameters come from the
    route match, query parameters only when the view declares them, and a
    ``request`` argument gets a synthetic request carrying the same query.
    """

    def fetch(endpoint: str, params: dict[str, str]) -> Any:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/" + endpoint.split("?", 1)[0].lstrip("/"),
            "query_string": urlencode(params).encode(),
            "headers": [],
        }
        for route in app.router.routes:
            if not isinstance(route, APIRoute) or "GET" not in route.methods:
                continue
            match, child = route.matches(scope)
            if match != Match.FULL:
                continue
            func = route.endpoint
            if inspect.iscoroutinefunction(func):
                raise LookupError("async view")
            path_params = child.get("path_params", {})
            kwargs: dict[str, Any] = {}
            for name, par in inspect.signature(func).parameters.items():
                if par.annotation in (Request, "Request"):
                    kwargs[name] = Request({**scope, "path_params": path_params})
                elif name in path_params:
                    kwargs[name] = path_params[name]
                elif name in params:
                    kwargs[name] = params[name]
            return func(**kwargs)
        raise LookupError("no such view")

    return fetch


def _http(exc: rx.ExportError) -> HTTPException:
    return HTTPException(exc.status, {"message": str(exc)})


def register(
    app: FastAPI,
    get_wizard: Callable[[], Wizard],
    catalog: Callable[[], dict[str, dict[str, Any]]],
) -> None:
    """Add the preview, the queue, request, approve, download and options."""
    fetch = view_fetcher(app)

    @app.get("/advisor/reports/preview")
    def report_preview(report_id: str = "") -> str:
        rid = report_id.strip()
        if not rid:
            return "#### Export preview\nChoose a generated report to preview."
        wiz = get_wizard()
        try:
            run = rx.run_info(wiz.target, rid)
        except Exception as exc:  # pylint: disable=broad-except
            rx.LOG.info("reports: run store unreadable (%s)", type(exc).__name__)
            return "#### Export preview\nReport store unavailable."
        if run is None:
            raise HTTPException(404, {"message": "unknown report"})
        secs = rx.sections(run, catalog(), fetch, limit=rx.PREVIEW_ROWS)
        return rx.preview_markdown(run, secs)

    @app.get("/advisor/reports/exports")
    def export_queue(state: str = rx.PENDING) -> list[dict[str, Any]]:
        try:
            return rx.queue_rows(get_wizard().target, state.strip() or rx.PENDING)
        except rx.ExportError as exc:
            raise _http(exc) from exc

    @app.post("/advisor/reports/exports/request")
    def export_request(body: ExportRequest) -> dict[str, str]:
        try:
            export_id = rx.request_export(
                get_wizard().target, body.report_id.strip(), body.format.strip()
            )
        except rx.ExportError as exc:
            raise _http(exc) from exc
        return {"export_id": export_id, "state": rx.PENDING}

    @app.post("/advisor/reports/exports/approve")
    def export_approve(body: ExportApproval) -> dict[str, Any]:
        wiz = get_wizard()
        try:
            return rx.approve_export(
                wiz.store,
                wiz.target,
                body.export_id.strip(),
                body.role.strip(),
                catalog(),
                fetch,
                body.lineage_id,
            )
        except rx.ExportError as exc:
            raise _http(exc) from exc

    @app.get("/advisor/reports/exports/download")
    def export_download(export_id: str = "") -> Response:
        wiz = get_wizard()
        try:
            data, sha, fmt = rx.download(wiz.store, wiz.target, export_id.strip())
        except rx.ExportError as exc:
            raise _http(exc) from exc
        return Response(
            content=data,
            media_type=rx.FORMATS[fmt],
            headers={
                "Content-Disposition": f'attachment; filename="{sha}.{fmt}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/options/export_reports")
    def export_report_options() -> list[dict[str, str]]:
        return [
            {"label": r["title"], "value": r["report_id"]}
            for r in report_rows(get_wizard().target)
            if r["report_id"]
        ]

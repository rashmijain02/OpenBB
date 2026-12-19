"""FastAPI service for the document import wizard (#1488).

Run: ``uvicorn portfolio_utils.import_wizard.app:app --port 6140``.

Configuration (environment):

* ``IMPORT_WIZARD_EVIDENCE_DIR``  evidence store root (required; the compose
  service bind-mounts ``/mnt/data2/openbb-evidence`` at ``/evidence``).
* ``IMPORT_WIZARD_PUBLISH_TARGET`` ``sandbox`` (default: SQLite in
  ``staging/``) or ``mysql`` (live; also needs
  ``IMPORT_WIZARD_MYSQL_DATABASE`` and the DB_* settings).
* ``IMPORT_WIZARD_PM_CANONICAL``  opt-in (off by default): the PM views read the
  effective ``openbb_portfolio`` generations instead of the CSV positions table
  (needs ``PDP_PORTFOLIO_DB_*`` and ``PDP_READ_API_OWNER_ID``; no ``DB_*``
  fallback; #1574).
* ``IMPORT_WIZARD_MAX_BYTES``     upload size limit (default 10 MiB).
* ``IMPORT_WIZARD_TOKEN_FILE`` / ``IMPORT_WIZARD_TOKEN``  bearer token. Every
  route except ``/health``, ``/widgets.json`` and ``/apps.json`` requires
  ``Authorization: Bearer <token>``; with no token configured they answer
  503 (fail closed).
* ``IMPORT_WIZARD_ALLOWED_ORIGINS`` CORS origins (comma separated).

Besides the wizard's own widgets, the app serves two advisor widgets over the
accepted Fidelity history (#1495): ``GET /advisor/income/monthly``
(``pm_pf_income``) and ``GET /advisor/equity_comp/vesting``
(``adv_plan_vesting``), plus their ``/options/owners`` and
``/options/accounts`` choices. They sit behind the same token gate, as do
the tax widgets (#1506): ``GET /pm/tax/gains_budget`` (``pm_tx_kpis``) and
``GET /pm/tax/harvest_candidates`` (``pm_tx_tlh``), previews only, and the
tax-year widgets (#1505): ``GET /advisor/tax/{status,compare,missing,
brackets,payments,contributions}`` (``adv_tax_*``), a rough estimate that is
not tax or filing advice. Goals and
projections (#1504): ``GET /advisor/goals``, ``/advisor/goal_progress``,
``/advisor/retirement_projection``, ``/pm/goal_fan``, ``/pm/goal_success``.

Connector control (#1558): ``/owner/session`` and ``/connectors/{provider}/...``
(see ``connector_routes``). Mutating controls need the token plus an owner
session (``IMPORT_WIZARD_OWNER_SECRET[_FILE]``, ``IMPORT_WIZARD_OWNER_ID``) and
its ``X-CSRF-Token``; ``POST .../sync-jobs`` only enqueues.

Fidelity connection panel (#1566): ``GET /advisor/connectors/snaptrade/status``
and ``/accounts`` (read only) and the owner-gated
``POST /connectors/snaptrade/accounts/{account_ref}/decision`` (see
``connector_panel``).

API sync batches (#1571): ``GET /advisor/connectors/snaptrade/sync-batches``
(read only) and the owner-gated
``POST /connectors/snaptrade/sync-batches/{batch_id}/decision`` (approve, hold
or reject the exact reviewed candidate; see ``sync_batches``).

Auto-publish policies (#1578): ``GET /advisor/connectors/snaptrade/auto-publish-policies``
(read only) and the owner-gated ``POST .../auto-publish-policies`` (create a
version; refused unless ``PDP_AUTO_PUBLISH_ENABLED=1``) and
``POST .../auto-publish-policies/revoke`` (see ``auto_publish_routes``).

Pointer rollback (#1640, PRD 21 step 3): ``GET /owner/pointer-rollback``
(read only: one account/resource chain, no amounts) and the owner-gated
``POST /owner/pointer-rollback`` (move the effective generation to an earlier
accepted one with a recorded decision; see ``pointer_rollback_routes``).

No access log, and the app logs ids, states, counts and hashes only.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.pm.rebalance import ConfigError as PMConfigError
from portfolio_utils.pm.rollup import use_canonical
from portfolio_utils.pm.widgets import render as pm_render
from portfolio_utils.portfolio_db.connector_control import ConnectorControl
from portfolio_utils.portfolio_db.erasure import ErasureService
from portfolio_utils.portfolio_db.wire_contract import (
    NOT_CONFIGURED,
    UNAVAILABLE,
    error_headers,
    error_object,
)

from . import (
    IMPORTER_VERSION,
    advisor_accounts,
    advisor_canonical,
    advisor_reads,
    config_store,
    networth,
    owner_auth,
    tax_estimate,
    tax_lots,
)
from .auto_publish_routes import (
    PolicyStore,
    default_store as default_policy_store,
    register as register_auto_publish,
)
from .cli_api import register as register_cli_api
from .config_widgets import readout
from .connector_panel import (
    PanelSources,
    default_sources,
    register as register_panel,
)
from .connector_routes import (
    build_control,
    build_erasure,
    register as register_connectors,
)
from .evidence_widgets import build_router as build_evidence_router
from .export_routes import register as register_exports
from .importers import FACT_TABLES
from .intake_routes import register as register_intake
from .masking import mask_label
from .owner_console import (
    CONSOLE_PATHS,
    register as register_owner_console,
)
from .owner_controls import (
    SHELL_PATHS as CONTROLS_SHELL_PATHS,
    register as register_owner_controls,
)
from .pointer_rollback_routes import (
    RollbackStore,
    default_store as default_rollback_store,
    register as register_pointer_rollback,
)
from .publish import SqlTarget, mysql_target, sandbox_target
from .report_routes import register as register_reports
from .service import UploadRequest, Wizard, WizardError
from .store import EvidenceStore, StoreError, check_upload_id
from .sweep_classification_routes import (
    SweepStore,
    default_store as default_sweep_store,
    register as register_sweep_classification,
)
from .sync_batches import (
    ReviewSources,
    default_sources as default_review_sources,
    register as register_sync_batches,
)
from .validate import Limits
from .widgets import (
    apps_manifest,
    duplicate_rows,
    history_rows,
    preview_rows,
    quarantine_rows,
    render_wizard,
    widgets_manifest,
)

LOG = logging.getLogger("portfolio_utils.import_wizard")

TOKEN_ENV = "IMPORT_WIZARD_TOKEN"  # noqa: S105  # nosec B105 - env var name
TOKEN_FILE_ENV = "IMPORT_WIZARD_TOKEN_FILE"  # noqa: S105  # nosec B105
# The owner console shell (#1612) is constant bytes with no data: a browser
# navigation cannot send a bearer, and every data route it calls stays gated.
# The owner controls shell (#1694) is the same kind of page.
OPEN_PATHS = (
    frozenset({"/health", "/widgets.json", "/apps.json"})
    | CONSOLE_PATHS
    | CONTROLS_SHELL_PATHS
)


def _not_configured(message: str) -> dict[str, Any]:
    """503 detail: settings are missing; an operator must act (not retryable)."""
    return {"message": message, "code": NOT_CONFIGURED, "retryable": False}


def _unavailable(message: str) -> dict[str, Any]:
    """503 detail: a store could not be read and nothing changed (retryable)."""
    return {"message": message, "code": UNAVAILABLE, "retryable": True}


def configured_token() -> str:
    """Return the bearer token (file wins, read per request), or ``""``."""
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", TOKEN_FILE_ENV)
            return ""
    return os.environ.get(TOKEN_ENV, "").strip()


def build_target(root: Path) -> SqlTarget:
    """Return the publish target (sandbox unless the owner switched it)."""
    kind = os.environ.get("IMPORT_WIZARD_PUBLISH_TARGET", "sandbox").strip().lower()
    if kind == "mysql":
        return mysql_target(os.environ.get("IMPORT_WIZARD_MYSQL_DATABASE", "").strip())
    if kind != "sandbox":
        raise RuntimeError("IMPORT_WIZARD_PUBLISH_TARGET must be sandbox or mysql")
    path = os.environ.get("IMPORT_WIZARD_SANDBOX_DB", "").strip() or str(
        root / "staging" / "sandbox-publish.sqlite"
    )
    return sandbox_target(path)


def pm_render_source(target: Any, view: str, params: dict[str, str]) -> Any:
    """:func:`pm_render` over the opt-in canonical generations (#1574).

    Off by default (``IMPORT_WIZARD_PM_CANONICAL``): the CSV path is then
    untouched. On, but missing ``PDP_PORTFOLIO_DB_*`` / ``PDP_READ_API_OWNER_ID``:
    503 (names only), never a silent fallback to the CSV table.
    """
    try:
        source = pm_canonical.from_env()
    except pm_canonical.CanonicalConfigError as exc:
        raise HTTPException(503, _not_configured(str(exc))) from exc
    if source is None:
        return pm_render(target, view, params)
    with use_canonical(source):
        return pm_render(target, view, params)


def advisor_source(as_of: Any) -> advisor_canonical.AdvisorRead | None:
    """Return the canonical advisor read at ``as_of`` (#1573), or None.

    Canonical by default (#1692, ``IMPORT_WIZARD_ADVISOR_CANONICAL`` unset):
    in force whenever a ``PDP_PORTFOLIO_DB_*`` / ``PDP_READ_API_OWNER_ID``
    setting is present; incomplete settings are a 503 (names only), never a
    silent CSV fallback. None: the legacy register answers, labelled
    ``not_configured`` unless the flag explicitly selects ``legacy``.
    """
    try:
        source = advisor_canonical.from_env()
    except pm_canonical.CanonicalConfigError as exc:
        raise HTTPException(503, _not_configured(str(exc))) from exc
    return None if source is None else source.read(as_of)


def register_goal_routes(api: FastAPI, get_wizard: Any) -> None:
    """Goals, funding and projections (#1504, AC-13); projections, not advice."""

    def goal_view(view: str, request: Request) -> Any:
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render_source(get_wizard().target, view, params)
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @api.get("/advisor/goals")
    def advisor_goals(request: Request) -> Any:
        """Goals, funding and projections (#1504, AC-13); not advice."""
        return goal_view("goals", request)

    @api.get("/advisor/goal_progress")
    def advisor_goal_progress(request: Request) -> Any:
        """Funded % per goal (#1504, AC-13)."""
        return goal_view("goal_progress", request)

    @api.get("/advisor/retirement_projection")
    def advisor_retirement_projection(request: Request) -> Any:
        """Retirement goal P10/P50/P90 fan (#1504, AC-13); not advice."""
        return goal_view("retirement_projection", request)


def create_app(
    wizard: Wizard | None = None,
    control: ConnectorControl | None = None,
    panel: PanelSources | None = None,
    clock: Callable[[], datetime] | None = None,
    erasure: ErasureService | None = None,
    review: ReviewSources | None = None,
    policies: PolicyStore | None = None,
    rollbacks: RollbackStore | None = None,
    sweeps: SweepStore | None = None,
) -> FastAPI:
    """Build the app (tests pass their own wizard, control, panel, clock, eraser,
    review, policies, rollbacks, sweeps).
    """
    app = FastAPI(
        title="Import wizard", docs_url=None, redoc_url=None, openapi_url=None
    )
    origins = [
        o.strip()
        for o in os.environ.get("IMPORT_WIZARD_ALLOWED_ORIGINS", "").split(",")
        if o.strip()
    ]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
    state: dict[str, Any] = {
        "wizard": wizard,
        "control": control,
        "panel": panel,
        "erasure": erasure,
    }

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        # #1695: the read API's ``{code, message, retryable}`` error object.
        # Workspace forms show ``message`` in their toast. A route's refusal
        # ``reason`` (or ``code``) becomes ``code``; ``detail`` repeats the
        # raw detail for one release (deprecated).
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or "")
            code = detail.get("code") or detail.get("reason")
            retryable = detail.get("retryable")
        else:
            message, code, retryable = str(detail), None, None
        body = error_object(exc.status_code, message, code, retryable)
        body["detail"] = detail
        headers = {**(exc.headers or {}), **error_headers(exc.status_code)}
        return JSONResponse(body, exc.status_code, headers=headers)

    def gate_error(status: int, message: str, code: str | None = None) -> JSONResponse:
        body = error_object(status, message, code)
        body["detail"] = message  # deprecated alias, one release
        return JSONResponse(body, status, headers=error_headers(status))

    def get_wizard() -> Wizard:
        if state["wizard"] is None:
            root = os.environ.get("IMPORT_WIZARD_EVIDENCE_DIR", "").strip()
            if not root:
                raise HTTPException(
                    503, _not_configured("evidence store is not configured")
                )
            limits = Limits(
                max_bytes=int(
                    os.environ.get("IMPORT_WIZARD_MAX_BYTES", str(10 * 1024 * 1024))
                )
            )
            store = EvidenceStore(root)
            store.ensure()
            state["wizard"] = Wizard(store, build_target(Path(root)), limits)
        return state["wizard"]

    def resolve_household_refs(query: str) -> str:
        pairs = parse_qsl(query, keep_blank_values=True)
        try:
            target = get_wizard().target
        except HTTPException:
            target = None
        out: list[tuple[str, str]] = []
        for key, value in pairs:
            if key == "household_id" and config_store.is_household_ref(value):
                found = ""
                if target is not None:
                    found = config_store.resolve_household_ref(target, value)
                out.append((key, found))
            else:
                out.append((key, value))
        return urlencode(out)

    # #1535: the header and widgets carry an opaque household reference
    # (/options/households); every route that takes ``household_id`` gets the
    # household it names, resolved here (unknown: empty). Registered before
    # the token gate, so it runs after it.
    @app.middleware("http")
    async def household_refs(request: Request, call_next):  # type: ignore[no-untyped-def]
        query = request.scope.get("query_string", b"").decode("latin-1")
        if "household_id=hh-" in query:
            resolved = await run_in_threadpool(resolve_household_refs, query)
            request.scope["query_string"] = resolved.encode("latin-1")
        return await call_next(request)

    @app.middleware("http")
    async def token_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method == "OPTIONS" or request.url.path in OPEN_PATHS:
            return await call_next(request)
        expected = configured_token()
        if not expected:
            return gate_error(503, "import wizard token not configured", NOT_CONFIGURED)
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.strip().encode(), expected.encode()
        ):
            # #1695: 401 like the read API (403 is the owner-session refusal).
            return gate_error(401, "authorized connection required")
        return await call_next(request)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            wiz = get_wizard()
            ready = wiz.store.ready()
            target = wiz.target.name.split(":", 1)[0]
        except (HTTPException, OSError, RuntimeError):
            ready, target = False, "unconfigured"
        body = {
            "status": "ok" if ready else "degraded",
            "evidence_store": ready,
            "publish_target": target,
            "importer_version": IMPORTER_VERSION,
            "token_gate": bool(configured_token()),
        }
        if not ready:
            code = NOT_CONFIGURED if target == "unconfigured" else UNAVAILABLE
            raise HTTPException(503, {**body, "code": code})
        return body

    @app.get("/widgets.json")
    def widgets_json() -> JSONResponse:
        return JSONResponse(widgets_manifest())

    @app.get("/apps.json")
    def apps_json() -> JSONResponse:
        return JSONResponse(apps_manifest())

    def selected_state(upload_id: str) -> dict[str, Any] | None:
        wiz = get_wizard()
        upload_id = (upload_id or "").strip() or wiz.latest_pending()
        if not upload_id:
            states = wiz.store.list_states()
            return states[0] if states else None
        try:
            return wiz.store.load_state(check_upload_id(upload_id))
        except StoreError:
            return None

    @app.get("/options/uploads")
    def upload_options() -> list[dict[str, str]]:
        out = [{"label": "Newest waiting for review", "value": ""}]
        for s in get_wizard().store.list_states()[:50]:
            out.append(
                {
                    "label": f'{s["upload_id"]} · {s["institution"]} {s["doc_type"]} · {s["state"]}',
                    "value": s["upload_id"],
                }
            )
        return out

    @app.get("/w/wizard", response_class=HTMLResponse)
    def wizard_widget(upload_id: str = "") -> HTMLResponse:
        wiz = get_wizard()
        return HTMLResponse(
            render_wizard(wiz.store.list_states(), selected_state(upload_id))
        )

    @app.get("/w/preview")
    def preview_widget(upload_id: str = "") -> list[dict[str, Any]]:
        return preview_rows(selected_state(upload_id))

    app.include_router(build_evidence_router(lambda: get_wizard().store))

    @app.get("/w/history")
    def history_widget() -> list[dict[str, Any]]:
        return history_rows(get_wizard().store.list_receipts())

    def account_context(
        snapshot_date: str, as_of: str, account: str
    ) -> tuple[Wizard, advisor_accounts.Snapshot, str]:
        wiz = get_wizard()
        day = advisor_accounts.parse_as_of(snapshot_date or as_of)
        scope = (account or "").strip()[:100]
        return wiz, advisor_accounts.load_snapshot(wiz.target, day, scope), scope

    def recon_rows(wiz: Wizard, day: Any, scope: str) -> list[dict[str, Any]] | None:
        if not wiz.store.ready():
            return None
        return advisor_accounts.reconciliation_rows(
            wiz.target, wiz.store.list_receipts(), scope, day
        )

    @app.get("/options/accounts")
    def account_options() -> list[dict[str, str]]:
        """Register labels (#1492), then masked labels of imported data (#1495)."""
        target = get_wizard().target
        snap = advisor_accounts.load_snapshot(target, advisor_accounts.parse_as_of(""))
        labels = [a.label for a in snap.register]
        try:
            labels += [o["value"] for o in advisor_reads.account_options(target)[1:]]
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("account options unavailable: %s", type(exc).__name__)
        return [{"label": "All accounts", "value": ""}] + [
            {"label": label, "value": label} for label in dict.fromkeys(labels)
        ]

    @app.get("/advisor/accounts/health")
    def accounts_health(
        snapshot_date: str = "", as_of: str = "", account: str = ""
    ) -> list[dict[str, Any]]:
        wiz, snap, scope = account_context(snapshot_date, as_of, account)
        canonical = advisor_source(snap.as_of)
        rows = recon_rows(wiz, snap.as_of, scope)
        cards = advisor_accounts.health_cards(
            snap, None if rows is None else advisor_accounts.break_count(rows)
        )
        if canonical is None:
            return advisor_canonical.fallback_rows(cards)
        return advisor_canonical.label_rows(cards, canonical)

    @app.get("/advisor/accounts/coverage")
    def accounts_coverage(
        snapshot_date: str = "",
        as_of: str = "",
        account: str = "",
        household_id: str = "",
        account_scope: str = "all",
    ) -> str:
        """Coverage for one household and account scope (trust bar, #1535)."""
        scope = (account_scope or "all").strip()
        if scope not in networth.SCOPES:
            raise HTTPException(
                422, {"message": f"account_scope must be one of {networth.SCOPES}"}
            )
        keep = (
            None
            if scope == "all"
            else lambda kind, tax: networth.kind_in_scope(kind, tax, scope)
        )
        snap = advisor_accounts.load_snapshot(
            get_wizard().target,
            advisor_accounts.parse_as_of(snapshot_date or as_of),
            (account or "").strip()[:100],
            household_id.strip()[:64],
            keep=keep,
        )
        canonical = advisor_source(snap.as_of)
        text = advisor_accounts.coverage_markdown(snap)
        if canonical is None:
            return advisor_canonical.fallback_markdown(text)
        return advisor_canonical.label_markdown(text, canonical)

    @app.get("/advisor/accounts/reconciliation")
    def accounts_reconciliation(
        snapshot_date: str = "", as_of: str = "", account: str = ""
    ) -> list[dict[str, Any]]:
        wiz, snap, scope = account_context(snapshot_date, as_of, account)
        rows = recon_rows(wiz, snap.as_of, scope)
        if rows is None:
            raise HTTPException(503, _unavailable("evidence store is not ready"))
        return rows

    @app.get("/advisor/accounts/refresh_log")
    def accounts_refresh_log(account: str = "") -> list[dict[str, Any]]:
        return advisor_accounts.refresh_log_rows(
            get_wizard().store, (account or "").strip()[:100]
        )

    @app.get("/advisor/networth/kpis")
    def networth_kpis(
        as_of: str = "", household_id: str = "", account_scope: str = "all"
    ) -> list[dict[str, Any]]:
        """Net worth, liquid cash, invested, liabilities, savings rate (#1496)."""
        day = advisor_accounts.parse_as_of(as_of)
        canonical = advisor_source(day)
        broker = None if canonical is None else canonical.broker
        uncovered = None if canonical is None else canonical.uncovered
        backed = None if canonical is None else canonical.register_backed
        try:
            result = networth.compute(
                get_wizard().target,
                day,
                household_id[:64],
                account_scope,
                broker=broker,
                uncovered=uncovered,
                register_backed=backed,
            )
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc
        cards = networth.kpi_cards(result)
        if canonical is None:
            return advisor_canonical.fallback_rows(cards)
        return advisor_canonical.label_rows(cards, canonical)

    @app.get("/advisor/networth/history")
    def networth_history(
        as_of: str = "",
        household_id: str = "",
        account_scope: str = "all",
        months: int = 12,
    ) -> dict[str, Any]:
        """Month-end net worth for the last ``months`` months (#1496)."""
        day = advisor_accounts.parse_as_of(as_of)
        canonical = advisor_source(day)
        broker = None if canonical is None else canonical.broker
        uncovered = None if canonical is None else canonical.uncovered
        backed = None if canonical is None else canonical.register_backed
        try:
            results = networth.history(
                get_wizard().target,
                day,
                months,
                household_id[:64],
                account_scope,
                broker=broker,
                uncovered=uncovered,
                register_backed=backed,
            )
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc
        figure = networth.history_figure(results)
        if canonical is None:
            return advisor_canonical.fallback_figure(figure)
        return advisor_canonical.label_figure(figure, canonical)

    @app.get("/w/quarantine")
    def quarantine_widget() -> list[dict[str, Any]]:
        return quarantine_rows(get_wizard().store.list_quarantine())

    @app.get("/pm/config/{view}")
    def config_view(view: str, request: Request) -> Any:
        """Owner configuration readouts (#1493); the version in force at as_of."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return readout(get_wizard().target, view, params)
        except KeyError as exc:
            raise HTTPException(404, {"message": "unknown view"}) from exc
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @app.get("/pm/{view}")
    def pm_view(view: str, request: Request) -> Any:
        """Bucket rollup views (#1500, AC-09) over positions and owner config."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render_source(get_wizard().target, view, params)
        except KeyError as exc:
            raise HTTPException(404, {"message": "unknown view"}) from exc
        except PMConfigError as exc:
            # A bad owner input (e.g. a non-numeric tax_input): fail closed;
            # the owner must fix it, so a repeat cannot succeed.
            raise HTTPException(503, _not_configured(str(exc))) from exc
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @app.get("/advisor/target_drift")
    def target_drift_view(request: Request) -> Any:
        """Household asset-class mix vs the owner's targets (#1501, AC-10)."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render_source(get_wizard().target, "target_drift", params)
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    register_goal_routes(app, get_wizard)

    @app.get("/w/duplicates")
    def duplicates_widget() -> list[dict[str, Any]]:
        return duplicate_rows(get_wizard().store.list_states())

    # -- Advisor widgets over the accepted Fidelity history (#1495) ---------
    def read_target() -> SqlTarget:
        return get_wizard().target

    @app.get("/options/owners")
    def owners_options() -> list[dict[str, str]]:
        """Owners of uploads and receipts (#1498) and of imported data (#1495)."""
        store = get_wizard().store
        owners = {s.get("owner", "") for s in store.list_states()}
        owners |= {r.get("owner", "") for r in store.list_receipts()}
        try:
            owners |= {o["value"] for o in advisor_reads.owner_options(read_target())}
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("owner options unavailable: %s", type(exc).__name__)
        return [{"label": "All owners", "value": ""}] + [
            {"label": o, "value": o} for o in sorted(owners - {""})
        ]

    @app.get("/options/households")
    def households_options() -> list[dict[str, str]]:
        """Households with an owner configuration (AC-02), for the header (#1535).

        Values are opaque references (never the name; resolved server-side by
        the household_refs middleware). Labels are masked (more than 4
        digits: last 4 only); a store that cannot be read answers 503, never
        an empty list.
        """
        try:
            known = config_store.households(read_target())
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("household options unavailable: %s", type(exc).__name__)
            raise HTTPException(
                503, _unavailable("owner configuration unavailable")
            ) from exc
        LOG.info("household options: %d", len(known))
        return [
            {"label": mask_label(h), "value": config_store.household_ref(h)}
            for h in known
        ]

    @app.get("/advisor/income/monthly")
    def income_monthly(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        group_by: str = "",
    ) -> dict[str, Any]:
        return advisor_reads.income_monthly(
            read_target(),
            owner=owner.strip(),
            account=account.strip(),
            as_of=advisor_reads.parse_as_of(snapshot_date),
            group_by=group_by.strip(),
        )

    @app.get("/advisor/equity_comp/vesting")
    def equity_vesting(
        owner: str = "", account: str = "", snapshot_date: str = ""
    ) -> list[dict[str, Any]]:
        return advisor_reads.vesting_schedule(
            read_target(),
            owner=owner.strip(),
            account=account.strip(),
            as_of=advisor_reads.parse_as_of(snapshot_date),
        )

    # -- Tax lots and harvesting (#1506, AC-15); preview only ----------------
    def tax_params(
        owner: str, account: str, snapshot_date: str, household_id: str
    ) -> dict[str, Any]:
        return {
            "owner": owner.strip(),
            "account": account.strip(),
            "as_of": advisor_reads.parse_as_of(snapshot_date),
            "household": household_id.strip(),
        }

    @app.get("/pm/tax/gains_budget")
    def tax_gains_budget(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        household_id: str = "",
    ) -> list[dict[str, Any]]:
        return tax_lots.gains_budget(
            read_target(), **tax_params(owner, account, snapshot_date, household_id)
        )

    @app.get("/pm/tax/harvest_candidates")
    def tax_harvest_candidates(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        household_id: str = "",
        group_by: str = "",
    ) -> list[dict[str, Any]]:
        return tax_lots.harvest_candidates(
            read_target(),
            **tax_params(owner, account, snapshot_date, household_id),
            group_by=group_by.strip(),
        )

    register_intake(app, get_wizard)

    # -- Tax year status, estimate and contributions (#1505, AC-14) ---------
    def tax_year_route(name: str) -> None:
        fn = getattr(tax_estimate, name)

        def handler(
            owner: str = "",
            account: str = "",
            snapshot_date: str = "",
            household_id: str = "",
        ) -> list[dict[str, Any]]:
            return fn(
                read_target(),
                **tax_params(owner, account, snapshot_date, household_id),
            )

        app.add_api_route(
            f"/advisor/tax/{name}", handler, methods=["GET"], name=f"tax_{name}"
        )

    for route in tax_estimate.ROUTES:
        tax_year_route(route)
    register_reports(app, get_wizard)
    register_exports(app, get_wizard, widgets_manifest)
    register_cli_api(app, get_wizard)

    # Connector control plane (#1558): owner session + CSRF on top of the token.
    def get_control() -> ConnectorControl:
        if state["control"] is None:
            state["control"] = build_control()
        return state["control"]

    # Local erasure (FS-039 #1580): built lazily, cached (its confirm-token key
    # lives in the service), None -> the erasure routes answer 503.
    def get_erasure() -> ErasureService | None:
        if state["erasure"] is None:
            state["erasure"] = build_erasure(get_control())
        return state["erasure"]

    sessions = owner_auth.OwnerSessions()
    register_connectors(app, get_control, sessions, configured_token, get_erasure)

    # Fidelity connection panel (#1566): read-only status and mapping review;
    # mapping decisions need the same owner session + CSRF.
    def get_panel() -> PanelSources:
        if state["panel"] is None:
            state["panel"] = default_sources(get_control)
        return state["panel"]

    register_panel(app, get_panel, sessions, configured_token, clock)
    register_owner_console(app)
    # Owner controls page (#1694): consent, pause/resume, disconnect, erasure
    # and rollback over the routes above, with the same owner session + CSRF.
    register_owner_controls(app)

    # API sync batch review (#1571): read-only list; approve/hold/reject of the
    # exact candidate needs the same owner session + CSRF.
    app.state.review = review

    def get_review() -> ReviewSources:
        if app.state.review is None:
            app.state.review = default_review_sources()
        return app.state.review

    register_sync_batches(app, get_review, sessions)

    # Auto-publish policy versions (#1578): off by default; create and revoke
    # need the same owner session + CSRF.
    app.state.policies = policies

    def get_policies() -> PolicyStore | None:
        if app.state.policies is None:
            app.state.policies = default_policy_store()
        return app.state.policies

    register_auto_publish(app, get_policies, sessions)

    # Pointer rollback (#1640): read-only chain listing; the move needs the same
    # owner session + CSRF and records an append-only owner decision.
    app.state.rollbacks = rollbacks

    def get_rollbacks() -> RollbackStore | None:
        if app.state.rollbacks is None:
            app.state.rollbacks = default_rollback_store()
        return app.state.rollbacks

    register_pointer_rollback(app, get_rollbacks, sessions)

    # Sweep classification (#1634): the owner records whether a holding is
    # already inside the account's cash; owner session + CSRF, append-only.
    app.state.sweeps = sweeps

    def get_sweeps() -> SweepStore | None:
        if app.state.sweeps is None:
            app.state.sweeps = default_sweep_store()
        return app.state.sweeps

    register_sweep_classification(app, get_sweeps, sessions)

    async def json_body(request: Request, limit: int) -> dict[str, Any]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, {"message": "upload larger than the limit"})
        raw = await request.body()
        if len(raw) > limit:
            raise HTTPException(413, {"message": "upload larger than the limit"})
        try:
            body = json.loads(raw or b"{}")
        except ValueError as exc:
            raise HTTPException(400, {"message": "invalid JSON"}) from exc
        if not isinstance(body, dict):
            raise HTTPException(400, {"message": "invalid JSON"})
        return body

    @app.post("/upload")
    async def upload(request: Request, background: BackgroundTasks) -> dict[str, str]:
        wiz = get_wizard()
        body = await json_body(request, wiz.limits.max_bytes * 4 // 3 + 65536)
        institution, _, doc_type = str(body.get("document") or "").partition(":")
        file_field = body.get("file")
        try:
            meta = json.loads(file_field) if isinstance(file_field, str) else file_field
            if not isinstance(meta, dict) or not meta.get("data"):
                raise ValueError("no file")
            data = base64.b64decode(str(meta["data"]), validate=True)
            as_of = _parse_date(body.get("as_of"))
            req = UploadRequest(
                institution=institution,
                doc_type=doc_type,
                filename=str(meta.get("name") or ""),
                data=data,
                owner=str(body.get("owner") or ""),
                account_label=str(body.get("account_label") or ""),
                as_of=as_of,
            )
            upload_id = wiz.submit(req)
        except (ValueError, binascii.Error, WizardError) as exc:
            message = (
                str(exc) if isinstance(exc, WizardError) else "choose a file to upload"
            )
            raise HTTPException(422, {"message": message}) from exc
        background.add_task(wiz.process, upload_id)
        return {
            "message": f"{upload_id} queued: validating now",
            "upload_id": upload_id,
        }

    @app.post("/decide")
    async def decide(request: Request) -> dict[str, str]:
        wiz = get_wizard()
        body = await json_body(request, 65536)
        params = (
            body.get("widget_params")
            if isinstance(body.get("widget_params"), dict)
            else {}
        )
        upload_id = str(params.get("upload_id") or body.get("upload_id") or "").strip()
        upload_id = upload_id or wiz.latest_pending()
        if not upload_id:
            raise HTTPException(409, {"message": "nothing is waiting for review"})
        try:
            if body.get("accept") and not body.get("reject"):
                receipt = wiz.accept(upload_id)
                tables = receipt.get("tables", {})
                published = sum(
                    tables.get(t, {}).get("inserted", 0) for t in FACT_TABLES
                )
                return {
                    "message": f"{upload_id} accepted: {published} rows published "
                    f"to {receipt.get('target', '?')}; receipt written"
                }
            if body.get("reject") and not body.get("accept"):
                wiz.reject(upload_id)
                return {"message": f"{upload_id} rejected and quarantined"}
        except (WizardError, StoreError) as exc:
            raise HTTPException(409, {"message": str(exc)}) from exc
        raise HTTPException(422, {"message": "choose accept or reject"})

    return app


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise WizardError("as-of date is not a date") from exc


app = create_app()

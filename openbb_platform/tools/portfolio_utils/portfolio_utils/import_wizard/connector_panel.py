"""Fidelity connection panel: status, freshness, coverage, mapping review (#1566).

FS-025, PRD 12.1 ("Personal Financial Advisor / Accounts" and "Settings &
Health"), 12.3, FR-037, FR-041 and 15.3. Two Workspace widgets on the import
wizard backend, built only from the already-landed backends:

* ``snaptrade_status`` (Accounts and Settings & Health): one status row from
  the connector control plane (#1558) and the restricted mirror read API's
  metadata (#1561): provider, read-only mode, configured and connection
  state, gate reason, last successful retrieval and publication, freshness
  (PRD 16: warn at 36 h, escalate at 72 h), a generic error category and
  non-financial operational counts. No credential, account number or value.
* ``snaptrade_accounts`` (Accounts): the owner's mapping review over the
  mapping engine (#1557). One row per discovered account with its masked
  label, kind, link state (a discovered account with no owner decision is
  **excluded**), open review kind, the top suggestion with its evidence, and
  coverage dates. Rows are stamped ``private_no_model``; the account handle is
  the mirror's opaque HMAC ``account_ref``, never the provider id.

Routes (all behind the app's widget-token gate)::

    GET  /advisor/connectors/snaptrade/status    status row (read only)
    GET  /advisor/connectors/snaptrade/accounts  review rows (read only)
    POST /connectors/snaptrade/accounts/{account_ref}/decision

The decision route is the only mutation. It needs the owner session cookie and
its ``X-CSRF-Token`` (:mod:`.owner_auth`), exactly like the #1558 controls; the
widget token alone is refused, and so is every GET. The owner is the session's,
never one named in the body. GETs never enqueue, fetch or call a broker.

Each decision bumps the owner's policy epoch through the control plane
(``record_mapping_change``), so a batch fetched or approved under the previous
mapping is refused by the snapshot publisher (#1569, ``policy_epoch_changed``).
The review then shows the decision as pending until a read confirms it, and
after 20 s as a background state with its elapsed time (PRD 12.3). "Last
retrieved" (fetch time) and "Data as of" (newest complete provider date) are
separate columns. Both are native Workspace ``table`` widgets with no custom
controls, so keyboard navigation is Workspace's own grid behaviour.

Both widgets carry the ``snaptrade_`` prefix, so the manifest sets
``disableRetrievalForCopilot`` and the advisor agent denies them before
retrieval (the status widget is reduced to the D5 allowlist instead). The
paths are restricted for every MCP profile in ``capability_policy.json``.
Logs carry counts, actions and error classes only.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from portfolio_utils import ai_privacy
from portfolio_utils.portfolio_db import (
    freshness as shared_freshness,
    wire_contract as wc,
)
from portfolio_utils.portfolio_db.connector_control import (
    PROVIDERS,
    ConnectorControl,
    ControlError,
)
from portfolio_utils.portfolio_db.mapping import (
    ACTIONS,
    DecisionRequest,
    DiscoveredAccount,
    MappingEngine,
    MappingError,
)
from portfolio_utils.portfolio_db.read_api.errors import ReadApiError
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorScope,
    account_ref as mirror_account_ref,
)

from . import owner_auth
from .masking import mask_label_in_place

LOG = logging.getLogger("portfolio_utils.import_wizard.connector_panel")

PROVIDER = "snaptrade"
SOURCE_LABEL = "Fidelity via SnapTrade - read-only; data may be delayed"
STATUS_PATH = "/advisor/connectors/snaptrade/status"
ACCOUNTS_PATH = "/advisor/connectors/snaptrade/accounts"
DECISION_PATH = "/connectors/snaptrade/accounts/{account_ref}/decision"
PANEL_PATHS = (STATUS_PATH, ACCOUNTS_PATH, DECISION_PATH)
# Registered route templates: the provider is a path parameter checked against
# the control plane's PROVIDERS, like the #1558 routes.
STATUS_ROUTE = "/advisor/connectors/{provider}/status"
ACCOUNTS_ROUTE = "/advisor/connectors/{provider}/accounts"
DECISION_ROUTE = "/connectors/{provider}/accounts/{account_ref}/decision"
# privacy.py ERROR_CATEGORIES (the D5 allowlist); anything else is "unknown".
ERROR_CATEGORIES = frozenset(
    {"auth", "rate_limited", "timeout", "unavailable", "configuration", "validation"}
)
FAILED_RUN_STATES = frozenset({"failed", "cancelled"})
COVERAGE_COMPLETE = frozenset({"complete", "verified_empty"})  # mirror DB states
# #1695: shown with the read API's ``cache_state`` spelling.
COVERAGE_LABELS = {"verified_empty": wc.VERIFIED_EMPTY}
COVERAGE_LIMIT = 500
COVERAGE_MAX_PAGES = 20  # beyond this, coverage is reported unknown
SYNC_RUNS_LIMIT = 20
# PRD 12.3: no endless spinner; a decision not yet confirmed by a read shows
# as pending, and after 20 s as a background state with its elapsed time.
PENDING_FOREGROUND = timedelta(seconds=20)
FINISHED_RUN_STATES = frozenset({"complete", "incomplete", "failed", "cancelled"})
BODY_LIMIT = 4096
_REF = re.compile(r"acct_[0-9a-f]{24}")
_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_CATEGORY_TO_KIND = {
    "investment": "investment",
    "retirement": "investment",
    "deposit": "deposit",
    "cash": "deposit",
    "credit": "credit",
}


@dataclass
class PanelSources:
    """What the panel reads: each part optional, missing parts fail closed.

    ``mapping`` is the owner's mapping engine (no MySQL repository exists yet,
    so the default is ``None``: the review answers 503 instead of an empty
    list). ``mirror`` is a :class:`MirrorReadService`-like reader and
    ``scope`` its owner/binding/ref key; without them coverage is unknown.
    """

    control: Callable[[], ConnectorControl]
    mapping: MappingEngine | None = None
    mirror: Any = None
    scope: MirrorScope | None = field(default=None, repr=False)
    # (owner, source key) -> (expected link state, decided at): decisions not
    # yet confirmed by a review read (PRD 12.3 pending state).
    pending: dict[tuple[str, str], tuple[str, datetime]] = field(
        default_factory=dict, repr=False
    )


def default_sources(control: Callable[[], ConnectorControl]) -> PanelSources:
    """Build the panel from the environment (missing parts stay ``None``).

    The mirror scope comes from the mirror read API's own settings
    (``PDP_MIRROR_API_OWNER_ID``, ``..._BINDING_ID``, ``..._REF_KEY[_FILE]``)
    and is used only when its owner is this app's configured owner.
    """
    # pylint: disable=import-outside-toplevel
    from portfolio_utils.snaptrade_cache.read_api import (  # noqa: PLC0415
        router as mirror_router,
    )

    scope: MirrorScope | None = None
    mirror: Any = None
    try:
        owner = os.environ.get(mirror_router.OWNER_ENV, "").strip().lower()
        binding = os.environ.get(mirror_router.BINDING_ENV, "").strip().lower()
        key = mirror_router.configured_ref_key()
        if owner and binding and owner == owner_auth.configured_owner_id().lower():
            scope = MirrorScope(owner, binding, key)
            mirror = mirror_router.default_service()
    except ReadApiError as exc:
        LOG.info("connector panel: mirror not configured (%s)", type(exc).__name__)
    return PanelSources(control=control, mapping=None, mirror=mirror, scope=scope)


# -- helpers -----------------------------------------------------------------


def _parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso(value: datetime | None) -> str | None:
    return wc.instant(value)


def freshness(
    last_success: datetime | None, now: datetime, *, known: bool = True
) -> str | None:
    """``never``, ``fresh``, ``warn`` (>= 36 h), ``escalate`` (>= 72 h) or ``None``.

    Thresholds and the inclusive ``>=`` rule come from the shared
    :mod:`portfolio_utils.portfolio_db.freshness` (#1620); this panel keeps no copy.

    ``None`` (unknown) when there is no timestamp and the mirror could not be
    read: absence of evidence is not "never".
    """
    if last_success is None:
        return "never" if known else None
    state = shared_freshness.classify(last_success, now)
    return None if state == "unknown" else state  # a future timestamp is unknown


def error_category(error_class: Any) -> str:
    """Collapse a mirror error class onto the D5 generic categories."""
    if error_class is None or error_class == "":
        return "none"
    text = str(error_class)
    return text if text in ERROR_CATEGORIES else "unknown"


def _ref(scope: MirrorScope, rec: DiscoveredAccount) -> str | None:
    return mirror_account_ref(scope.ref_key, rec.binding_id, rec.provider_account_id)


def _coverage_pages(sources: PanelSources) -> dict[str, Any] | None:
    """Every coverage record (cursor-followed); ``None`` if it cannot be complete."""
    data: list[Any] = []
    cursor: str | None = None
    for _ in range(COVERAGE_MAX_PAGES):
        body = sources.mirror.coverage(
            sources.scope, cursor=cursor, limit=COVERAGE_LIMIT
        )
        data.extend((body or {}).get("data") or [])
        cursor = ((body or {}).get("pagination") or {}).get("next_cursor")
        if not cursor:
            return {"data": data}
    LOG.info("connector panel: coverage exceeds %d pages", COVERAGE_MAX_PAGES)
    return None


def _mirror_read(sources: PanelSources, what: str) -> dict[str, Any] | None:
    """Mirror metadata; ``None`` when not configured, unavailable or partial."""
    if sources.mirror is None or sources.scope is None:
        return None
    try:
        if what == "coverage":
            return _coverage_pages(sources)
        return sources.mirror.sync_status(sources.scope, limit=SYNC_RUNS_LIMIT)
    except ReadApiError as exc:
        LOG.info(
            "connector panel: mirror %s unavailable (%s)", what, type(exc).__name__
        )
        return None


def _latest_coverage(body: dict[str, Any] | None) -> dict[tuple[str, str], dict]:
    """Newest coverage record per (account_ref, resource); rows come newest first."""
    out: dict[tuple[str, str], dict] = {}
    for row in (body or {}).get("data") or []:
        if not isinstance(row, dict) or not row.get("account_ref"):
            continue
        key = (str(row["account_ref"]), str(row.get("resource") or ""))
        out.setdefault(key, row)
    return out


def _coverage_text(rows: list[dict[str, Any]]) -> str:
    parts = []
    for row in sorted(rows, key=lambda r: str(r.get("resource") or "")):
        state = str(row.get("state") or "unknown")
        state = COVERAGE_LABELS.get(state, state)
        through = row.get("complete_through")
        text = f"{row.get('resource')}: {state}"
        if through:
            text += f" through {through}"
        parts.append(text)
    return "; ".join(parts) or "no coverage recorded"


# -- status ------------------------------------------------------------------


def status_row(
    sources: PanelSources,
    owner_id: str,
    *,
    now: datetime,
    owner_controls_ready: bool,
) -> dict[str, Any]:
    """One operational status row (D5 vocabulary plus operational extras)."""
    control = sources.control().status(owner_id, PROVIDER)
    sync = _mirror_read(sources, "sync_status")
    coverage = _mirror_read(sources, "coverage")
    summary = ((sync or {}).get("meta") or {}).get("summary") or {}
    runs = (sync or {}).get("data") or []
    state_counts = {
        str(k): int(v)
        for k, v in (summary.get("state_counts") or {}).items()
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }
    retrieved = _parse_instant(control.get("last_successful_retrieval_at"))
    # #1695: the mirror's canonical name; ``last_success_at`` is deprecated.
    mirror_success = _parse_instant(
        summary.get(wc.LAST_RETRIEVAL) or summary.get("last_success_at")
    )
    if mirror_success and (retrieved is None or mirror_success > retrieved):
        retrieved = mirror_success
    latest = _latest_coverage(coverage)
    complete = sum(1 for r in latest.values() if r.get("state") in COVERAGE_COMPLETE)
    mirror_state = "not_configured"
    if sources.mirror is not None and sources.scope is not None:
        mirror_state = "connected" if sync is not None else "unavailable"
    counts: dict[str, int] = {}
    if sync is not None:
        counts["sync_runs"] = sum(state_counts.values())
        counts["failed_sync_runs"] = sum(
            n for s, n in state_counts.items() if s in FAILED_RUN_STATES
        )
    approved: int | None = None
    excluded: int | None = None
    if sources.mapping is not None and sources.scope is not None:
        engine = sources.mapping
        states = [
            engine.link_state(owner_id, rec.source_key)
            for rec in engine.discoveries(owner_id)
        ]
        approved = sum(1 for s in states if s == "included")
        excluded = sum(1 for s in states if s == "excluded")
        counts["pending_review_items"] = len(engine.open_review_items(owner_id))
    # The newest finished run: a queued or running one has no outcome yet.
    finished = [
        r for r in runs if isinstance(r, dict) and r.get("state") in FINISHED_RUN_STATES
    ]
    last_error = finished[0].get("error_class") if finished else None
    published = _iso(_parse_instant(control.get(wc.LAST_PUBLICATION)))
    return {
        "source": SOURCE_LABEL,
        "provider": PROVIDER,
        "read_only": True,
        "configured": bool(control.get("configured")),
        "connection_state": str(control.get("connection_state") or "unconfigured"),
        "blocked": bool(control.get("blocked")),
        "blocked_reason": control.get("blocked_reason"),
        "policy_epoch": control.get("policy_epoch"),
        "queued_jobs": control.get("queued_jobs"),
        wc.LAST_RETRIEVAL: _iso(retrieved),
        # #1695: normalised to ``Z``; the old key is a deprecated alias.
        wc.LAST_PUBLICATION: published,
        "last_successful_publication_at": published,
        "data_as_of": _data_as_of(latest) if coverage is not None else None,
        "freshness": freshness(retrieved, now, known=sync is not None),
        "error_category": error_category(last_error) if sync is not None else None,
        "mirror": mirror_state,
        "coverage_complete": complete if coverage is not None else None,
        "coverage_incomplete": len(latest) - complete if coverage is not None else None,
        "approved_accounts": approved,
        "excluded_accounts": excluded,
        "owner_controls": "ready" if owner_controls_ready else "not_configured",
        "billable_operations": "blocked",
        "operational_counts": counts,
    }


# -- mapping review ----------------------------------------------------------


def _data_as_of(latest: dict[tuple[str, str], dict]) -> str | None:
    """Newest provider data date with complete coverage (not the fetch time)."""
    dates = [
        str(r["complete_through"])
        for r in latest.values()
        if r.get("state") in COVERAGE_COMPLETE and r.get("complete_through")
    ]
    return max(dates) if dates else None


def _evidence_text(evidence: tuple[Any, ...]) -> str:
    parts = []
    for ev in evidence:
        outcome = {True: "match", False: "differs", None: "unknown"}[ev.matched]
        parts.append(f"{ev.field}: {outcome} ({ev.strength})")
    return "; ".join(parts)


def _decision_status(
    sources: PanelSources, owner_id: str, key: str, state: str, now: datetime
) -> str:
    """Confirm, or report as pending, an owner decision (PRD 12.3)."""
    entry = sources.pending.get((owner_id, key))
    if entry is None:
        return "settled"
    expected, at = entry
    if state == expected:
        sources.pending.pop((owner_id, key), None)
        return "confirmed"
    elapsed = int((now - at).total_seconds())
    if now - at < PENDING_FOREGROUND:
        return f"pending ({elapsed} s)"
    return f"pending in background ({elapsed} s); showing last known state"


def review_rows(
    sources: PanelSources, owner_id: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Return the owner's mapping review rows, stamped private/no-model."""
    now = now or datetime.now(timezone.utc)
    engine, scope = sources.mapping, sources.scope
    if engine is None or scope is None:
        raise HTTPException(
            503,
            {
                "message": "account mapping review not configured",
                **wc.NOT_CONFIGURED_503,
            },
        )
    body = _mirror_read(sources, "coverage")
    coverage = _latest_coverage(body)
    labels = {a.id: a.masked_label for a in engine.accounts(owner_id)}
    rows: list[dict[str, Any]] = []
    for rec in engine.discoveries(owner_id):
        ref = _ref(scope, rec)
        state = engine.link_state(owner_id, rec.source_key)
        item = engine.review_item_for(owner_id, rec.source_key)
        open_item = item if item is not None and item.status == "open" else None
        top = open_item.suggestions[0] if open_item and open_item.suggestions else None
        link = next(
            (
                lk
                for lk in reversed(engine.links(owner_id))
                if lk.source_key == rec.source_key and lk.effective_to is None
            ),
            None,
        )
        mapped_to = link.account_id if link is not None else None
        rows.append(
            {
                "account_ref": ref,
                # Provider free text (institution, raw type) may carry digits:
                # the joined label is masked as a whole (all digits counted).
                "account": mask_label_in_place(
                    " ".join(
                        p
                        for p in (
                            rec.institution_name,
                            rec.account_type,
                            rec.masked_number,
                        )
                        if p
                    )
                ),
                "kind": _CATEGORY_TO_KIND.get(str(rec.category or "").lower(), "other"),
                "state": state,
                "included": state == "included",
                "mapped_to": labels.get(mapped_to) if mapped_to else None,
                "review": open_item.kind if open_item else "decided",
                "suggested_account_id": top.account_id if top else None,
                "suggested_account": labels.get(top.account_id) if top else None,
                "evidence": _evidence_text(top.evidence) if top else "",
                "coverage": (
                    _coverage_text(
                        [row for (r, _), row in coverage.items() if r == ref]
                    )
                    if body is not None
                    else "unknown: coverage not available"
                ),
                "decision_status": _decision_status(
                    sources, owner_id, rec.source_key, state, now
                ),
                "next_action": _next_action(state, open_item),
            }
        )
    LOG.info("connector panel: review rows=%d", len(rows))
    if not rows:
        return []  # nothing discovered yet: no private fact to stamp
    return ai_privacy.label(rows, [PROVIDER])


def _next_action(state: str, item: Any) -> str:
    if item is not None and item.kind == "continuity":
        return "confirm continuity with the predecessor account, or keep excluded"
    if item is not None and item.kind == "joint_duplicate":
        return "map to the twin's account, or keep excluded"
    if state == "included":
        return "included; exclude to stop using it"
    return "excluded until you accept it (include_new or map_existing)"


def _find(sources: PanelSources, owner_id: str, ref: str) -> DiscoveredAccount:
    engine, scope = sources.mapping, sources.scope
    if engine is None or scope is None:
        raise HTTPException(
            503,
            {
                "message": "account mapping review not configured",
                **wc.NOT_CONFIGURED_503,
            },
        )
    if not _REF.fullmatch(ref):
        raise HTTPException(404, {"message": "unknown account"})
    for rec in engine.discoveries(owner_id):
        if _ref(scope, rec) == ref:
            return rec
    raise HTTPException(404, {"message": "unknown account"})


def _decision_request(owner_id: str, key: str, body: dict[str, Any]) -> DecisionRequest:
    action = body.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise HTTPException(422, {"message": "unknown action"})
    fields: dict[str, str | None] = {}
    for name, pattern in (
        ("target_account_id", _ID),
        ("household_id", _ID),
        ("base_currency", _CURRENCY),
    ):
        value = body.get(name)
        if value is not None and (
            not isinstance(value, str) or not pattern.fullmatch(value)
        ):
            raise HTTPException(422, {"message": f"invalid {name}"})
        fields[name] = value
    return DecisionRequest(
        owner_id=owner_id,
        source_key=key,
        action=action,
        decided_by="owner",
        target_account_id=fields["target_account_id"],
        household_id=fields["household_id"],
        base_currency=fields["base_currency"],
    )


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


# -- widgets -----------------------------------------------------------------


def _col(name: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": name, "headerName": header, **kw}


PANEL_WIDGETS: dict[str, dict[str, Any]] = {
    "snaptrade_status": {
        "name": "Fidelity Connection",
        "description": SOURCE_LABEL + ". Connection state, freshness, coverage and "
        "error category only; never credentials, account numbers or values. "
        "Retrieved and data-as-of times are separate. Changes need the owner "
        "session (connector controls), not this widget.",
        "category": "Accounts",
        "subCategory": "Connections",
        "type": "table",
        "endpoint": STATUS_PATH.lstrip("/"),
        "gridData": {"w": 40, "h": 6},
        "refetchInterval": 60000,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("source", "Source", width=280),
                    _col("connection_state", "Connection"),
                    _col("blocked_reason", "Blocked because"),
                    _col("freshness", "Freshness"),
                    _col("last_successful_retrieval_at", "Last retrieved (UTC)"),
                    _col("data_as_of", "Data as of"),
                    _col(wc.LAST_PUBLICATION, "Last accepted (UTC)"),
                    _col("error_category", "Last error"),
                    _col("coverage_complete", "Complete", cellDataType="number"),
                    _col("coverage_incomplete", "Not complete", cellDataType="number"),
                    _col("approved_accounts", "Approved", cellDataType="number"),
                    _col("excluded_accounts", "Excluded", cellDataType="number"),
                    _col("queued_jobs", "Queued", cellDataType="number"),
                    _col("mirror", "Mirror"),
                    _col("owner_controls", "Owner controls"),
                    _col("billable_operations", "Billable calls"),
                ],
            }
        },
    },
    "snaptrade_accounts": {
        "name": "Fidelity Account Mapping",
        "description": "Discovered Fidelity accounts (masked) and their mapping. "
        "New accounts stay excluded until the owner accepts them; suggestions "
        "show their evidence and are never applied by themselves. Accept or "
        "exclude through the owner-session decision route.",
        "category": "Accounts",
        "subCategory": "Connections",
        "type": "table",
        "endpoint": ACCOUNTS_PATH.lstrip("/"),
        "gridData": {"w": 40, "h": 10},
        "refetchInterval": 60000,
        "disableRetrievalForCopilot": True,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("account", "Account"),
                    _col("kind", "Kind"),
                    _col("state", "Mapping"),
                    _col("decision_status", "Decision"),
                    _col("mapped_to", "Canonical account"),
                    _col("review", "Review"),
                    _col("suggested_account", "Suggested match"),
                    _col("evidence", "Match evidence", width=300),
                    _col("coverage", "Coverage", width=300),
                    _col("next_action", "Next action", width=260),
                    _col("account_ref", "Handle"),
                ],
            }
        },
    },
}


# -- routes ------------------------------------------------------------------


def register(
    app: FastAPI,
    get_sources: Callable[[], PanelSources],
    sessions: owner_auth.OwnerSessions,
    widget_token: Callable[[], str],
    clock: Callable[[], datetime] | None = None,
) -> None:
    """Add the panel's read routes and the owner-gated decision route."""
    now = clock or (lambda: datetime.now(timezone.utc))

    def checked(provider: str) -> None:
        if provider not in PROVIDERS or provider != PROVIDER:
            raise HTTPException(404, {"message": "unknown connector"})

    @app.get(STATUS_ROUTE)
    def panel_status(provider: str) -> list[dict[str, Any]]:
        checked(provider)
        row = status_row(
            get_sources(),
            owner_auth.configured_owner_id(),
            now=now(),
            owner_controls_ready=owner_auth.config_problem(widget_token()) is None,
        )
        return [row]

    @app.get(ACCOUNTS_ROUTE)
    def panel_accounts(provider: str) -> list[dict[str, Any]]:
        checked(provider)
        return review_rows(get_sources(), owner_auth.configured_owner_id(), now())

    @app.post(DECISION_ROUTE)
    async def decide(
        provider: str, account_ref: str, request: Request
    ) -> dict[str, Any]:
        # Owner session + CSRF first: nothing is read before authority is shown.
        who = owner_auth.require_owner(request, sessions)
        checked(provider)
        body = await _body(request)
        sources = get_sources()
        rec = _find(sources, who, account_ref)
        req = _decision_request(who, rec.source_key, body)
        engine = sources.mapping
        if engine is None:  # _find already checked; keeps the type narrow
            raise HTTPException(
                503,
                {
                    "message": "account mapping review not configured",
                    **wc.NOT_CONFIGURED_503,
                },
            )
        control = sources.control()
        # Fence ordering (#1558/#1569). The mapping engine and the control plane
        # are separate stores, so the decision is bracketed by two epoch bumps:
        # 1. bump BEFORE deciding; if it fails, abort with no decision. A bump
        #    without a decision only makes in-flight batches stale (safe);
        # 2. decide;
        # 3. bump AFTER, so a batch fetched or approved between 1 and 3 (under
        #    the mapping that is being replaced) carries a stale epoch too.
        # A crash between 2 and 3 still leaves the decision fenced by bump 1.
        try:
            control.require_binding(who, provider)
            control.record_mapping_change(who, provider)
        except ControlError as exc:
            raise HTTPException(
                409, {"message": "connector is not configured"}
            ) from exc
        except Exception as exc:  # noqa: BLE001  # store outage: no decision
            LOG.warning("connector panel: epoch fence failed (%s)", type(exc).__name__)
            raise HTTPException(
                503,
                {
                    "message": "policy fence unavailable; no decision recorded",
                    **wc.UNAVAILABLE_503,
                },
            ) from exc
        at = now()
        try:
            decision = engine.decide(req, now=at)
        except MappingError as exc:
            LOG.info("connector panel: decision refused (%s)", exc.reason)
            raise HTTPException(
                409, {"message": "decision refused", "reason": exc.reason}
            ) from exc
        try:
            epoch = control.record_mapping_change(who, provider)
        except Exception as exc:  # noqa: BLE001  # decision stands, fenced by bump 1
            LOG.warning(
                "connector panel: second epoch fence failed (%s)", type(exc).__name__
            )
            raise HTTPException(
                503,
                {
                    "message": "decision recorded; second policy fence failed, retry "
                    "a read before publishing",
                    "decision_id": decision.id,
                    # #1695 review: the decision stands, so repeating the
                    # POST is not safe; the client must re-read instead.
                    "code": wc.PARTIALLY_APPLIED,
                    "retryable": False,
                },
            ) from exc
        state = engine.link_state(who, rec.source_key)
        sources.pending[(who, rec.source_key)] = (state, at)
        return {
            "message": "mapping decision recorded; pending until the review confirms",
            "decision_id": decision.id,
            "state": state,
            "decision_status": "pending",
            "policy_epoch": epoch,
        }

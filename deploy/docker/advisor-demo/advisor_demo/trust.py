"""Context & Trust Bar counters and header households, from real backends (#1535).

Everything here is read server-side from the existing token-gated backends:

* Coverage: Document Import ``/advisor/accounts/coverage`` (AC-01 register
  versus accounts with accepted data), for the header's household and
  account scope.
* Freshness: Portfolio Intelligence ``/pi/ops/freshness?raw=true`` (#1514).
  Stack-wide (the cache is shared), so the bar labels it "all data".
* Reviewed: Document Import ``/w/kpis`` (field review / intake, #1499).
  Documents carry no household or account scope, so it is "all accounts".
* Route: this service's own ``/ops/settings/models`` view (#1515).
* Households: Document Import ``/options/households`` (AC-02 owner config).

Configuration (compose sets it): ``ADVISOR_IMPORT_WIZARD_URL`` with
``IMPORT_WIZARD_TOKEN_FILE`` (or ``IMPORT_WIZARD_TOKEN``), and
``ADVISOR_PI_URL`` with ``PI_WIDGET_BACKEND_TOKEN_FILE`` (or
``PI_WIDGET_BACKEND_TOKEN``). A missing URL or token is ``not configured``;
a source that fails, times out or answers an unexpected shape is
``unavailable``. Nothing is ever a constant. Only counts leave this module
(household labels are digit-masked); logs carry states and counts only.

Household values are the import wizard's opaque references (never the
household name); it resolves them server-side. Counters are cached for
``COUNTER_TTL`` seconds per (as-of, household, account scope), failures
included, so a page of widgets or a down source is not hammered.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import settings_status

LOG = logging.getLogger("advisor_demo.trust")

TIMEOUT = 3.0
NOT_CONFIGURED = "not configured"
UNAVAILABLE = "unavailable"
NO_HOUSEHOLD = "no-household"
HOUSEHOLD_TTL = 60.0
COUNTER_TTL = 20.0
MAX_COUNTER_KEYS = 64
MAX_HOUSEHOLDS = 200
MAX_VALUE = 64

IMPORT_WIZARD = ("ADVISOR_IMPORT_WIZARD_URL", "IMPORT_WIZARD_TOKEN")
PORTFOLIO_INTEL = ("ADVISOR_PI_URL", "PI_WIDGET_BACKEND_TOKEN")


class NotConfigured(Exception):
    """The backend URL or its token is not configured."""


class SourceUnavailable(Exception):
    """The backend failed, timed out or answered an unexpected shape."""


def _token(name: str) -> str:
    path = os.environ.get(name + "_FILE", "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.environ.get(name, "").strip()


def _get_json(backend: tuple[str, str], path: str, query: dict[str, str]) -> Any:
    url_env, token_env = backend
    base = os.environ.get(url_env, "").strip().rstrip("/")
    token = _token(token_env)
    if not base or not token:
        raise NotConfigured
    url = base + path + ("?" + urlencode(query) if query else "")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        status, body = settings_status.HTTP_GET(url, headers, TIMEOUT)
    except (OSError, ValueError) as exc:
        raise SourceUnavailable from exc
    if status != 200:
        raise SourceUnavailable
    try:
        return json.loads(body)
    except ValueError as exc:
        raise SourceUnavailable from exc


def _count(pattern: str, text: str) -> int | None:
    match = re.search(pattern, text)
    return int(match.group(1)) if match else None


# --- fields ------------------------------------------------------------------
def coverage(as_of: str, household_id: str = "", account_scope: str = "all") -> str:
    """Count counted accounts with accepted data versus all counted accounts."""
    query = {"as_of": as_of, "account_scope": account_scope or "all"}
    if household_id and household_id != NO_HOUSEHOLD:
        query["household_id"] = household_id
    md = _get_json(IMPORT_WIZARD, "/advisor/accounts/coverage", query)
    if not isinstance(md, str) or "register unavailable" in md:
        raise SourceUnavailable
    if "No accounts registered yet" in md:
        return "unknown (no accounts registered)"
    included = _count(r"Included in net worth: (\d+)", md)
    excluded = _count(r"Excluded by the register: (\d+)", md)
    stale = _count(r"Stale: (\d+)", md)
    unknown = _count(r"Unknown \(no data on file\): (\d+)", md)
    if included is None or excluded is None or stale is None or unknown is None:
        raise SourceUnavailable
    unreadable = _count(r"Unavailable \(source unreadable\): (\d+)", md) or 0
    with_data = max(included - unknown - unreadable, 0)
    text = f"{with_data} of {included} accounts with accepted data"
    text += f" · {excluded} excluded · {stale} stale"
    if unreadable:
        text += f" · {unreadable} unreadable"
    return text


def freshness() -> str:
    """Count cache families fresh, stale or neither (plan-limited, empty, unknown)."""
    rows = _get_json(PORTFOLIO_INTEL, "/pi/ops/freshness", {"raw": "true"})
    if not isinstance(rows, list):
        raise SourceUnavailable
    states = [
        r["state"]
        for r in rows
        if isinstance(r, dict) and r.get("family") and isinstance(r.get("state"), str)
    ]
    if not states:
        raise SourceUnavailable
    fresh = states.count("fresh")
    stale = states.count("stale")
    other = len(states) - fresh - stale
    return f"🟢 {fresh} fresh 🟠 {stale} stale ⚪ {other} other"


def reviewed() -> str:
    """Count accepted documents this year and documents that need review."""
    cards = _get_json(IMPORT_WIZARD, "/w/kpis", {})
    if not isinstance(cards, list):
        raise SourceUnavailable
    values = {
        c["label"]: c["value"]
        for c in cards
        if isinstance(c, dict)
        and isinstance(c.get("label"), str)
        and isinstance(c.get("value"), int)
        and not isinstance(c.get("value"), bool)
    }
    needs = values.get("Needs review")
    accepted = [
        (label, v)
        for label, v in values.items()
        if re.fullmatch(r"Accepted \(\d{4}\)", label)
    ]
    if needs is None or len(accepted) != 1:
        raise SourceUnavailable
    label, count = accepted[0]
    year = label[len("Accepted (") : -1]
    return f"✅ {count} accepted ({year}) · 🔶 {needs} need review"


def route() -> str:
    """Describe the sidebar agent's model route (Settings & Health models view)."""
    rows = settings_status.model_rows()
    row = rows[0] if rows else {}
    if row.get("proxy") == NOT_CONFIGURED:
        return NOT_CONFIGURED
    state = row.get("state")
    alias = str(row.get("route", ""))
    if state == "ok":
        return f"🔒 {alias} via the LiteLLM relay"
    if state == "degraded":
        return f"⚠️ degraded ({alias})"
    return UNAVAILABLE


# Labels name the scope of sources that cannot follow the header's household
# and accounts.
FIELDS: dict[str, Callable[[dict[str, str]], str]] = {
    "Coverage": lambda p: coverage(
        p.get("as_of", ""), p.get("household_id", ""), p.get("account_scope", "all")
    ),
    "Freshness (all data)": lambda _p: freshness(),
    "Reviewed (all accounts)": lambda _p: reviewed(),
    "Route": lambda _p: route(),
}


def _safe(fn: Callable[[dict[str, str]], str], params: dict[str, str]) -> str:
    try:
        return fn(params)
    except NotConfigured:
        return NOT_CONFIGURED
    except Exception:  # pylint: disable=broad-except
        return UNAVAILABLE


_COUNTER_LOCK = threading.Lock()
_COUNTERS: dict[tuple[str, str, str], tuple[float, dict[str, str]]] = {}


def _now() -> float:
    return time.monotonic()


def counters(params: dict[str, str]) -> dict[str, str]:
    """Every trust-bar field, cached per scope for ``COUNTER_TTL``; never raises."""
    key = (
        str(params.get("as_of", "")),
        str(params.get("household_id", "")),
        str(params.get("account_scope", "all")),
    )
    with _COUNTER_LOCK:
        hit = _COUNTERS.get(key)
        if hit and _now() - hit[0] < COUNTER_TTL:
            return dict(hit[1])
    out = _fetch_counters(params)
    with _COUNTER_LOCK:
        if len(_COUNTERS) >= MAX_COUNTER_KEYS:
            _COUNTERS.pop(min(_COUNTERS, key=lambda k: _COUNTERS[k][0]))
        _COUNTERS[key] = (_now(), dict(out))
    return out


def _fetch_counters(params: dict[str, str]) -> dict[str, str]:
    with ThreadPoolExecutor(max_workers=len(FIELDS)) as pool:
        futures = {k: pool.submit(_safe, fn, params) for k, fn in FIELDS.items()}
        out = {k: f.result() for k, f in futures.items()}
    LOG.info(
        "context bar: %s",
        " ".join(
            f"{k.split()[0].lower()}={v if v in (NOT_CONFIGURED, UNAVAILABLE) else 'ok'}"
            for k, v in out.items()
        ),
    )
    return out


# --- households --------------------------------------------------------------
_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {}


def reset_cache() -> None:
    """Forget the cached households and counters (tests, config changes)."""
    with _LOCK:
        _CACHE.clear()
    with _COUNTER_LOCK:
        _COUNTERS.clear()


def _fetch_households() -> tuple[str, list[dict[str, str]]]:
    try:
        body = _get_json(IMPORT_WIZARD, "/options/households", {})
    except NotConfigured:
        return NOT_CONFIGURED, []
    except SourceUnavailable:
        return UNAVAILABLE, []
    if not isinstance(body, list):
        return UNAVAILABLE, []
    options: list[dict[str, str]] = []
    for item in body[:MAX_HOUSEHOLDS]:
        if not isinstance(item, dict):
            continue
        value, label = item.get("value"), item.get("label")
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE:
            continue
        shown = label if isinstance(label, str) and label else value
        options.append(
            {"label": settings_status.mask_digits(shown)[:MAX_VALUE], "value": value}
        )
    return "ok", options


def household_options() -> list[dict[str, str]]:
    """Header options: the configured households, or one explanatory entry."""
    with _LOCK:
        if _CACHE and time.monotonic() - _CACHE["at"] < HOUSEHOLD_TTL:
            state, options = _CACHE["state"], _CACHE["options"]
        else:
            state, options = _fetch_households()
            _CACHE.update(at=time.monotonic(), state=state, options=options)
            LOG.info("households: state=%s count=%d", state, len(options))
    if options:
        return [dict(o) for o in options]
    label = {
        "ok": "no household configured",
        NOT_CONFIGURED: "households not configured",
    }.get(state, "household list unavailable")
    return [{"label": label, "value": NO_HOUSEHOLD}]


def default_household() -> str:
    """Return the first configured household, else the no-household marker."""
    return household_options()[0]["value"]


def household_label(value: str) -> str:
    """Masked display label of a header household value."""
    for option in household_options():
        if option["value"] == value:
            return option["label"]
    return settings_status.mask_digits(value or "unknown household")[:MAX_VALUE]

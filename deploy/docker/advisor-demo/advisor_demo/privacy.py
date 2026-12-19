"""Source-lineage AI exclusion: server-side enforcement (#1559, FS-018, PRD 15.3).

SnapTrade evidence and the normalized financial facts published from it are
**private/no-model** (owner default D5 on #1542). No in-app AI path may send
them, or anything derived from them, to a model. Widget IDs alone are not
enough, so this module enforces the rule on three facts:

1. **Widget identity, before retrieval.** :func:`denied_before_retrieval` is
   checked before the agent asks Workspace for a widget's data, so a private
   widget's data is never even requested.
2. **Classification that travels with the data.** Producers stamp rows and
   derived aggregates with ``privacy_classification: private_no_model`` (or a
   ``source_lineage`` / ``source`` naming a private source), and text payloads
   that cannot carry a key with :data:`TEXT_MARKER`. :func:`screen` excludes a
   widget **wholesale** when any part of it carries the classification, so a
   mixed-source aggregate, a report or a markdown consumer never leaks the
   public half of a private computation.
3. **A last-line check at the send.** :func:`carries_private` runs over the
   final model messages (``llm.stream_chat``), so cached outputs, history or a
   path added later cannot carry classified content past the network boundary.

The only SnapTrade content a model may see is the status allowlist
(:func:`status_summary`): provider name, read-only mode, configured state,
last successful retrieval/publication timestamps, a generic error category
and approved non-financial operational counts. Every value is validated, so
free text (an account number, an owner name) cannot ride in an allowed field.

The producer copy of the wire constants is
``openbb_platform/tools/portfolio_utils/portfolio_utils/ai_privacy.py``; the
two are kept equal by a test (this image ships without that package).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

CLASSIFICATION_KEY = "privacy_classification"
PRIVATE_NO_MODEL = "private_no_model"
TEXT_MARKER = "<!-- privacy_classification: private_no_model -->"
LINEAGE_KEY = "source_lineage"
PRIVATE_SOURCES = frozenset({"snaptrade", "openbb_snaptrade_cache", "openbb_portfolio"})
PRIVATE_WIDGET_PREFIXES = ("snaptrade_", "pdp_")
# Raw-source widgets (import preview rows, raw documents) and anything served
# straight from a private source are never requested.
DENIED_WIDGET_IDS = frozenset({"import_preview", "adv_doc_evidence"})
# Status widgets: reduced to the D5 allowlist instead of being excluded.
STATUS_WIDGET_IDS = frozenset({"snaptrade_status"})

STATUS_PROVIDERS = frozenset({"snaptrade"})
STATUS_FLAGS = ("read_only", "configured")
# #1695: ``last_publication_at`` is the canonical name; the panel still sends
# ``last_successful_publication_at`` as a deprecated alias for one release.
STATUS_TIMESTAMPS = (
    "last_successful_retrieval_at",
    "last_publication_at",
    "last_successful_publication_at",
)
ERROR_CATEGORIES = frozenset(
    {
        "none",
        "auth",
        "rate_limited",
        "timeout",
        "unavailable",
        "configuration",
        "validation",
        "unknown",
    }
)
# Counts approved as non-financial operational metadata (never positions,
# holdings, accounts' values or transactions).
OPERATIONAL_COUNTS = frozenset(
    {
        "sync_runs",
        "failed_sync_runs",
        "pending_review_items",
        "quarantined_records",
        "published_batches",
    }
)
# Canonical advisor read status (#1573, ``advisor_canonical.ai_context``):
# an enumerated state, the data date and non-financial account counts only.
# Kept equal to the producer's constants by a test.
CANONICAL_STATES = frozenset(
    {
        "hit",
        "stale",
        "miss",
        "partial",
        "unavailable",
        "conflict",
        "mixed_currency",
        "no_historical_snapshot",
        "unknown",
    }
)
CANONICAL_COUNTS = frozenset(
    {"covered", "partial", "unmapped", "unverified_generations"}
)
# ASCII digits only (``\d`` matches any Unicode digit); the value must also
# parse as a real date/time (:func:`_valid_timestamp`).
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2})?)?"
)
_SOURCE_KEYS = (LINEAGE_KEY, "source")


def _private_source(value: Any) -> bool:
    values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    return any(str(v).strip().lower() in PRIVATE_SOURCES for v in values)


def carries_private(value: Any) -> bool:
    """Return True when any part of ``value`` is classified private/no-model.

    Walks dicts and lists at any depth (a nested derived aggregate counts) and
    treats any text mentioning the classification as classified (markdown
    marker, JSON serialised into a string, an earlier answer's echo).
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if PRIVATE_NO_MODEL in item:
                return True
        elif isinstance(item, dict):
            if item.get(CLASSIFICATION_KEY) == PRIVATE_NO_MODEL:
                return True
            if any(_private_source(item.get(k)) for k in _SOURCE_KEYS if k in item):
                return True
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
    return False


def _valid_timestamp(value: Any) -> bool:
    """Return True for an ASCII ISO-8601 date/date-time naming a real instant."""
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _enum(value: Any, allowed: frozenset[str]) -> bool:
    """Return True for a str in ``allowed`` (a list or dict is never hashed)."""
    return isinstance(value, str) and value in allowed


def _norm_id(widget_id: Any) -> str:
    return str(widget_id or "").strip().lower()


def is_status_widget(widget_id: Any) -> bool:
    """Return True for widgets reduced to the D5 status allowlist."""
    return _norm_id(widget_id) in STATUS_WIDGET_IDS


def denied_before_retrieval(widget_id: Any) -> bool:
    """Return True for widgets whose data the agent must never request.

    The id is normalised (``strip().lower()``) so a case or whitespace variant
    of a private id is denied too.
    """
    wid = _norm_id(widget_id)
    if is_status_widget(wid):
        return False
    return wid in DENIED_WIDGET_IDS or wid.startswith(PRIVATE_WIDGET_PREFIXES)


def status_summary(payload: Any) -> dict[str, Any]:
    """Project a status payload onto the D5 allowlist; drop anything else.

    Each kept value is validated (enumerated strings, real booleans, ISO
    timestamps, non-negative integer counts), so no free text survives. A
    table widget's single status row (``snaptrade_status``, #1566) is
    projected the same way; any other list yields nothing.
    """
    if isinstance(payload, list) and len(payload) == 1:
        payload = payload[0]
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}
    if _enum(payload.get("provider"), STATUS_PROVIDERS):
        out["provider"] = payload["provider"]
    for key in STATUS_FLAGS:
        if isinstance(payload.get(key), bool):
            out[key] = payload[key]
    for key in STATUS_TIMESTAMPS:
        value = payload.get(key)
        if _valid_timestamp(value):
            out[key] = value
    if _enum(payload.get("error_category"), ERROR_CATEGORIES):
        out["error_category"] = payload["error_category"]
    if _enum(payload.get("canonical_state"), CANONICAL_STATES):
        out["canonical_state"] = payload["canonical_state"]
        if _valid_timestamp(payload.get("as_of")):
            out["as_of"] = payload["as_of"]
        out.update(
            _counts(payload.get("account_counts"), CANONICAL_COUNTS, "account_counts")
        )
    counts = payload.get("operational_counts")
    if isinstance(counts, dict):
        kept = {
            k: v
            for k, v in counts.items()
            if k in OPERATIONAL_COUNTS
            and isinstance(v, int)
            and not isinstance(v, bool)
            and v >= 0
        }
        if kept:
            out["operational_counts"] = kept
    return out


def _counts(value: Any, allowed: frozenset[str], key: str) -> dict[str, Any]:
    """Keep only allowed, non-negative integer counts (never a bool)."""
    if not isinstance(value, dict):
        return {}
    kept = {
        k: v
        for k, v in value.items()
        if k in allowed and isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }
    return {key: kept} if kept else {}


def screen(
    received: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split received widget data into what may reach a model and what may not.

    Returns ``(allowed, excluded_widget_ids)``. A widget is excluded wholesale
    when it is denied by identity or any part of it (data, params, name)
    carries the private classification; a status widget is reduced to
    :func:`status_summary`.
    """
    allowed: list[dict[str, Any]] = []
    excluded: list[str] = []
    for widget in received:
        wid = str(widget.get("widget_id") or "")
        if denied_before_retrieval(wid) or carries_private(widget):
            excluded.append(wid)
            continue
        if is_status_widget(wid):
            allowed.append({**widget, "data": status_summary(widget.get("data"))})
        else:
            allowed.append(widget)
    return allowed, excluded

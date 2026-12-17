"""Source-lineage AI exclusion: the producer side (#1559, FS-018, PRD 15.3).

SnapTrade evidence and the normalized financial facts in the canonical
``openbb_portfolio`` database are **private/no-model**: no in-app AI path may
send them, or anything derived from them, to a model. This module is the one
place where widget backends classify data for that rule:

* :func:`collect_lineage` / :func:`observe` record the sources a computation
  read (the PM rollup reports every position's ``source`` on load), so a
  derived aggregate inherits the classification of its inputs;
* :func:`label` stamps a widget payload: dict and row payloads get the
  ``privacy_classification`` key, text payloads (which cannot carry a key)
  get :data:`TEXT_MARKER`;
* :func:`apply_manifest_controls` sets ``disableRetrievalForCopilot`` on every
  widget whose id or declared lineage is private (the second control).

The advisor agent (``deploy/docker/advisor-demo/advisor_demo/privacy.py``)
enforces the rule server-side on the same wire constants; a test keeps the two
copies equal (the agent image ships without this package).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

CLASSIFICATION_KEY = "privacy_classification"
PRIVATE_NO_MODEL = "private_no_model"
TEXT_MARKER = "<!-- privacy_classification: private_no_model -->"
LINEAGE_KEY = "source_lineage"  # optional: a row's sources, read by the agent
# Sources whose facts never reach a model: the SnapTrade mirror and the
# canonical database it publishes into (any fact there may be SnapTrade's).
PRIVATE_SOURCES = frozenset({"snaptrade", "openbb_snaptrade_cache", "openbb_portfolio"})
# Sources known to carry no private/no-model facts: the legacy positions,
# bank and activity tables (manual imports). A view whose lineage names
# anything else, or nothing at all, is unknown and fails closed (:func:`label`).
PUBLIC_SOURCES = frozenset({"positions", "bank", "activity"})
# Widget ids served straight from those sources follow this naming rule.
PRIVATE_WIDGET_PREFIXES = ("snaptrade_", "pdp_")

_LINEAGE: ContextVar[set[str] | None] = ContextVar("ai_privacy_lineage", default=None)


def is_private_source(source: Any) -> bool:
    """Return True when ``source`` names a private/no-model source."""
    return str(source or "").strip().lower() in PRIVATE_SOURCES


def classify(sources: Iterable[Any]) -> str | None:
    """``private_no_model`` when any source is private, else None."""
    return PRIVATE_NO_MODEL if any(is_private_source(s) for s in sources) else None


def observe(sources: Iterable[Any]) -> None:
    """Record sources read while a :func:`collect_lineage` block is active."""
    seen = _LINEAGE.get()
    if seen is not None:
        seen.update(str(s or "").strip().lower() for s in sources)


@contextmanager
def collect_lineage() -> Iterator[set[str]]:
    """Collect every source :func:`observe` reports inside the block."""
    seen: set[str] = set()
    token = _LINEAGE.set(seen)
    try:
        yield seen
    finally:
        _LINEAGE.reset(token)


def _stamp(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {**payload, CLASSIFICATION_KEY: PRIVATE_NO_MODEL}
    if isinstance(payload, list) and payload:
        return [_stamp(row) for row in payload]
    if isinstance(payload, str):
        return f"{TEXT_MARKER}\n{payload}"
    return {CLASSIFICATION_KEY: PRIVATE_NO_MODEL, "value": payload}


def lineage_known(sources: Iterable[Any]) -> bool:
    """Return True when ``sources`` is non-empty and all recognised."""
    names = {str(s or "").strip().lower() for s in sources}
    return bool(names) and names <= PUBLIC_SOURCES | PRIVATE_SOURCES


def label(payload: Any, sources: Iterable[Any]) -> Any:
    """Stamp ``payload`` (and each row of it) private unless provably public.

    A payload is public only when its lineage is known (:func:`lineage_known`)
    and names no private source; it is then returned unchanged. Anything else,
    including a view whose reader recorded no lineage (unknown), is stamped
    private/no-model: lineage fails closed. A stamped payload that cannot carry
    a key (a number, an empty list) is wrapped, so the classification is never
    lost on the way to a consumer.
    """
    sources = tuple(sources)
    if classify(sources) is None and lineage_known(sources):
        return payload
    return _stamp(payload)


def is_private_widget(widget_id: str, lineage: Iterable[Any] = ()) -> bool:
    """Return True for widgets served from, or declared over, private sources."""
    return str(widget_id).startswith(PRIVATE_WIDGET_PREFIXES) or bool(classify(lineage))


def apply_manifest_controls(
    manifest: dict[str, dict[str, Any]], lineage: Iterable[Any] = ()
) -> dict[str, dict[str, Any]]:
    """Set ``disableRetrievalForCopilot`` on every private widget (in place).

    ``lineage`` is the sources every widget in ``manifest`` is computed from.
    """
    lineage = tuple(lineage)
    for wid, spec in manifest.items():
        if is_private_widget(wid, lineage):
            spec["disableRetrievalForCopilot"] = True
    return manifest

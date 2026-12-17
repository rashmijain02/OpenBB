"""Reconnect continuity checks (FS-038 #1579; PRD FR-043, AT-22, US-06 item 2).

After :meth:`~.connector_control.ConnectorControl.reconnect` the binding is
``verifying``. The worker discovers the remote accounts once (the accounts
resource, read-only) and hands them to :func:`finish_reconnect`, which runs
:func:`verify_continuity` and records the outcome through
:meth:`~.connector_control.ConnectorControl.complete_reconnect`.

Continuity means the **same broker authorization** (the set of connection ids
seen for this binding equals the one recorded before the reconnect) and the
**same accounts** (every account included before is present again, nothing
new appeared, nothing was rejected and no review item is open for this
binding). Anything else is a mismatch: the binding goes to owner review and
nothing is merged. Discovery goes through
:meth:`~.mapping.MappingEngine.discover`, so a new remote id only ever opens
a ``continuity`` / ``mapping_required`` review item and never creates or
includes an account (FR-006, FR-007).

Pure domain logic: no network, adapter or database-driver imports. Logs carry
reason classes and counts only, never owner, binding, account or connection
ids.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .mapping import DiscoveredAccount, MappingEngine, source_key

logger = logging.getLogger(__name__)

REASONS = (
    "no_prior_mapping",
    "authorization_changed",
    "included_account_missing",
    "new_remote_account",
    "account_rejected",
    "review_open",
)


@dataclass(frozen=True)
class ContinuityResult:
    """Outcome of one continuity check (counts and reason classes only)."""

    continuous: bool
    reasons: tuple[str, ...]
    observed: int
    included_before: int
    new_review_items: int


def _binding_prefix(binding_id: str) -> str:
    return source_key(binding_id, "")


def verify_continuity(
    engine: MappingEngine,
    owner_id: str,
    binding_id: str,
    observed: Iterable[DiscoveredAccount],
    *,
    now: datetime,
) -> ContinuityResult:
    """Compare a reconnect's discovered accounts with the pre-reconnect mapping."""
    records = list(observed)
    if any(r.binding_id != binding_id for r in records):
        raise ValueError("binding_mismatch")
    prefix = _binding_prefix(binding_id)
    included = {
        lk.source_key
        for lk in engine.links(owner_id)
        if lk.link_state == "included"
        and lk.effective_to is None
        and lk.source_key.startswith(prefix)
    }
    known = {d.source_key: d for d in engine.discoveries(owner_id)}
    auth_before = {
        known[k].connection_id
        for k in included
        if k in known and known[k].connection_id is not None
    }
    result = engine.discover(owner_id, records, now=now)
    seen = {r.source_key for r in result.accepted}
    auth_now = {r.connection_id for r in result.accepted if r.connection_id}
    reasons: list[str] = []
    if not included:
        reasons.append("no_prior_mapping")
    elif auth_before != auth_now:
        reasons.append("authorization_changed")
    if included - seen:
        reasons.append("included_account_missing")
    if result.new_review_items:
        reasons.append("new_remote_account")
    if result.rejected:
        reasons.append("account_rejected")
    open_items = [
        i for i in engine.open_review_items(owner_id) if i.source_key.startswith(prefix)
    ]
    if open_items and not result.new_review_items:
        reasons.append("review_open")
    out = ContinuityResult(
        continuous=not reasons,
        reasons=tuple(reasons),
        observed=len(records),
        included_before=len(included),
        new_review_items=len(result.new_review_items),
    )
    logger.info(
        "reconnect continuity: continuous=%s reasons=%s observed=%d included=%d",
        out.continuous,
        ",".join(out.reasons) or "none",
        out.observed,
        out.included_before,
    )
    return out


def finish_reconnect(  # pylint: disable=too-many-arguments
    control: Any,
    engine: MappingEngine,
    owner_id: str,
    provider: str,
    observed: Iterable[DiscoveredAccount],
    *,
    reconnect_epoch: int,
    now: datetime,
) -> ContinuityResult:
    """Verify continuity for the reconnect that returned ``reconnect_epoch``."""
    binding = control.repo.binding(owner_id, provider)
    if binding is None or binding.owner_id != owner_id:
        raise ValueError("binding_missing")
    result = verify_continuity(engine, owner_id, binding.id, observed, now=now)
    control.complete_reconnect(owner_id, provider, binding.id, result, reconnect_epoch)
    return result

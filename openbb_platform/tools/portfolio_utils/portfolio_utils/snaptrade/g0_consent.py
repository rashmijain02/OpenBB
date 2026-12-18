"""Verify the G0 consent record before a live SnapTrade probe (#1711).

The probe's ``--g0-consent POLICY_VERSION`` names the owner's approval: the
``consent_policies`` row (the store the import-wizard consent routes write,
#1558) for the configured owner (``IMPORT_WIZARD_OWNER_ID``, read and checked
by :mod:`..portfolio_db.operator_auth` as for the operator CLIs, #1719), provider
``snaptrade`` and that policy version, which is unique per owner and provider.
Record ids are never asked for or shown. A live run is refused unless the
owner is configured, the version equals :data:`G0_POLICY_VERSION`, and the row:

* exists in a durable store (the MySQL control repository; an in-memory or
  unreachable store fails closed);
* is a G0 approval: provider ``snaptrade``, ``gate_ref`` exactly
  :data:`G0_GATE_REF` (``G0-1543``, as the #1543 disclosure packet tells the
  owner to record it), the read-only personal-key mode, and not revoked;
* is unexpired (:data:`~..portfolio_db.connector_control.CONSENT_MAX_AGE`,
  365 days) and not dated in the future;
* approves every resource the probe will read. A required resource outside
  :data:`~..portfolio_db.connector_control.APPROVABLE_RESOURCES` (orders) is
  refused before the lookup, even if a hand-written row listed it; the probe
  also refuses ``--live --include-orders`` outright.

Re-consent after a revocation needs a new policy version: ``consent_policies``
is unique on (owner_id, provider, policy_version) and a revoked row keeps its
key, so the same :data:`G0_POLICY_VERSION` can never be approved again. To let
the owner consent again, bump the constant in code (and the #1543 packet's
``policy_version``) and have the owner approve the new version.

Decline convention: the store has no decision column and only an approval
creates a row. A revoked row, or a row with any other ``gate_ref``, is
treated as a decline (or withdrawal) and refused.

The owner must match operator_auth's UUID pattern. A missing or malformed
owner refuses as ``owner_unconfigured`` before the store is asked; a row whose
owner is not the configured one refuses as ``unknown_record``.

Refusals carry a fixed reason token only. The record id, owner id and every
other stored value are never put into a message.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from typing import Protocol

from ..portfolio_db.connector_control import (
    APPROVABLE_RESOURCES,
    CONSENT_MAX_AGE,
    ConsentRecord,
    InMemoryControlRepository,
)
from ..portfolio_db.operator_auth import (
    OWNER_ID_ENV,
    Refused,
    check_owner,
    configured_owner_id,
)

__all__ = [
    "CONTROL_STORE_ENV",
    "G0_GATE_REF",
    "G0_POLICY_VERSION",
    "OWNER_ID_ENV",
    "G0Consent",
    "G0ConsentRefused",
    "ConsentLookup",
    "consent_store_from_env",
    "verify_g0_consent",
]

#: Same switch as the import-wizard routes; anything but ``mysql`` is memory.
CONTROL_STORE_ENV = "IMPORT_WIZARD_CONTROL_STORE"
G0_PROVIDER = "snaptrade"
G0_GATE_REF = "G0-1543"
G0_MODE = "personal_key_read_only"
#: Names the G0 disclosure version the owner approves (the #1543 packet's
#: ``policy_version``). Changing the disclosure means bumping this constant,
#: which refuses every older approval and so forces a fresh consent.
G0_POLICY_VERSION = "g0-pdp-2026-12-18.1"


class ConsentLookup(Protocol):  # pylint: disable=too-few-public-methods
    """A store that reads one consent row by its natural key (revoked included)."""

    def consent_record_for(
        self, owner_id: str, provider: str, policy_version: str
    ) -> ConsentRecord | None:
        """Return the row for owner, provider and policy version, or ``None``."""


class G0ConsentRefused(Exception):
    """The G0 record did not verify. ``reason`` is a fixed token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class G0Consent:
    """A verified G0 approval. Holds no id."""

    policy_version: str
    approved_resources: tuple[str, ...]


def consent_store_from_env(environ: Mapping[str, str]) -> ConsentLookup | None:
    """Return the durable consent store, or ``None`` when it would be memory.

    The MySQL repository reads its ``PDP_PORTFOLIO_DB_*`` settings from the
    same ``environ`` (never ``os.environ``) when first used; nothing connects
    here.
    """
    if environ.get(CONTROL_STORE_ENV, "").strip().lower() != "mysql":
        return None
    # pylint: disable=import-outside-toplevel
    from ..portfolio_db._migrate import default_connect  # noqa: PLC0415
    from ..portfolio_db.connector_control_mysql import (  # noqa: PLC0415
        MySqlControlRepository,
    )

    return MySqlControlRepository(connect=partial(default_connect, environ=environ))


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _owner_matches(owner: object, configured: str) -> bool:
    """Return whether ``owner`` is a UUID equal to ``configured`` (operator_auth)."""
    if not isinstance(owner, str):
        return False
    try:
        check_owner(owner, {OWNER_ID_ENV: configured})
    except Refused:
        return False
    return True


def verify_g0_consent(
    store: object | None,
    owner_id: str | None,
    version: str,
    *,
    now: datetime,
    required_resources: Iterable[str] = (),
    policy_version: str = G0_POLICY_VERSION,
) -> G0Consent:
    """Return the verified approval or raise :class:`G0ConsentRefused`."""
    # operator_auth's codes map onto this module's existing tokens; none of
    # them, nor any message here, carries the owner id.
    owner_id = configured_owner_id({OWNER_ID_ENV: owner_id or ""})
    if not _owner_matches(owner_id, owner_id):
        raise G0ConsentRefused("owner_unconfigured")
    if version != policy_version:
        raise G0ConsentRefused("stale_policy_version")
    required = set(required_resources)
    if not required <= APPROVABLE_RESOURCES:
        raise G0ConsentRefused("resource_not_approvable")
    if store is None or isinstance(store, InMemoryControlRepository):
        raise G0ConsentRefused("store_in_memory")
    lookup = getattr(store, "consent_record_for", None)
    if not callable(lookup):
        raise G0ConsentRefused("store_unavailable")
    try:
        record = lookup(owner_id, G0_PROVIDER, version)
    except Exception:  # pylint: disable=broad-exception-caught
        # driver errors may quote settings or SQL; never surface them
        raise G0ConsentRefused("store_unreachable") from None
    if (
        not isinstance(record, ConsentRecord)
        or not _owner_matches(record.owner_id, owner_id)
        or record.policy_version != version
    ):
        raise G0ConsentRefused("unknown_record")
    if (
        record.provider != G0_PROVIDER
        or record.gate_ref != G0_GATE_REF
        or record.mode != G0_MODE
    ):
        raise G0ConsentRefused("not_a_g0_approval")
    if record.revoked_at is not None:
        raise G0ConsentRefused("declined_or_revoked")
    now, approved = _utc(now), _utc(record.approved_at)
    if approved > now:
        raise G0ConsentRefused("consent_invalid")
    if now - approved > CONSENT_MAX_AGE:
        raise G0ConsentRefused("consent_expired")
    if not required <= set(record.approved_resources):
        raise G0ConsentRefused("resource_not_approved")
    return G0Consent(record.policy_version, tuple(record.approved_resources))

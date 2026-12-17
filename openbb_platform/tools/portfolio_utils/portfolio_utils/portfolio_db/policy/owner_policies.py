"""Owner create and revoke of auto-publish policy versions (FS-037, #1578).

Runs as ``pdp_owner_control`` (``PDP_PORTFOLIO_DB_*``) behind the import
wizard's owner session and CSRF token. See :mod:`.auto_publish` for what a
policy version is and how the gate uses it.

* **Create** binds explicit accounts and resources. Under the owner's policy
  epoch ``FOR UPDATE`` lock, in one transaction: the caller's
  ``expected_epoch`` must be current; there must be exactly one active consent
  and it must approve every requested resource; every account must have an
  open, included source link for the source kind; every open auto row (any
  auto mode) of each bound (account, resource) is ended (``superseded``), so a
  version without source cancellations also ends an older cancellation row; one row per
  (account, resource, mode) is inserted with the binding, and the epoch is
  bumped (``auto_publish_created``). The new epoch is the version number. It
  is refused while :func:`.auto_publish.enabled` is false.
* **Revoke** ends every open auto row of one version (or of all versions) and
  bumps the epoch (``auto_publish_revoked``) in one transaction. Revoking is
  always allowed: it only removes authority.

Dry run unless ``apply=True``. Logs carry counts and codes only.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .._migrate import PORTFOLIO_DATABASE, default_connect
from ..publish import snapshots as _snap
from . import auto_publish as ap

logger = logging.getLogger(__name__)

ENV_PREFIX = "PDP_PORTFOLIO_DB_"
SOURCE_KIND = "snaptrade"
REASON_CREATED = "auto_publish_created"
REASON_REVOKED = "auto_publish_revoked"
MAX_ACCOUNTS = 50
# The SnapTrade adapter's ``snaptrade.sync.ADAPTER_VERSION``. Kept here because
# portfolio_db never imports the adapter (import boundary); a test pins the two
# together, and a drift can only pause a scope (``schema_change``), never widen.
SNAPTRADE_ADAPTER_VERSION = "fs-024/1"
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MODES_SQL = "('auto_within_tolerance', 'auto_source_cancellation')"

SQL_LOCK_EPOCH = (
    "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs WHERE owner_id = %s FOR UPDATE"
)
SQL_EPOCH = "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs WHERE owner_id = %s"
SQL_INSERT_EPOCH = (
    "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class) "
    "VALUES (%s, %s, %s, %s)"
)
SQL_CONSENTS = (
    "SELECT id, approved_resources FROM consent_policies WHERE owner_id = %s "
    "AND provider = %s AND revoked_at IS NULL"
)
SQL_ACCOUNT_LINKED = (
    "SELECT COUNT(*) FROM account_source_links WHERE owner_id = %s "
    "AND account_id = %s AND source_kind = %s AND link_state = 'included' "
    "AND effective_to IS NULL"
)
# Every auto mode of the scope, whatever modes the new version binds: a v2
# without source cancellations must end v1's cancellation row too.
SQL_SUPERSEDE = (
    "UPDATE approval_policies SET effective_to = %s, ended_reason = %s "  # noqa: S608
    "WHERE owner_id = %s AND account_id = %s AND resource = %s "
    f"AND mode IN {_MODES_SQL} AND effective_to IS NULL"
)
SQL_INSERT_POLICY = (
    "INSERT INTO approval_policies (id, owner_id, account_id, resource, mode, "
    "tolerance, effective_from, policy_epoch) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
SQL_REVOKE_VERSION = (
    "UPDATE approval_policies SET effective_to = %s, ended_reason = %s "  # noqa: S608
    f"WHERE owner_id = %s AND policy_epoch = %s AND mode IN {_MODES_SQL} "
    "AND effective_to IS NULL"
)
SQL_REVOKE_ALL = (
    "UPDATE approval_policies SET effective_to = %s, ended_reason = %s "  # noqa: S608
    f"WHERE owner_id = %s AND mode IN {_MODES_SQL} AND effective_to IS NULL"
)
SQL_LIST = (
    "SELECT id, account_id, resource, mode, effective_from, effective_to, "  # noqa: S608
    f"ended_reason, policy_epoch FROM approval_policies WHERE owner_id = %s "
    f"AND mode IN {_MODES_SQL} ORDER BY effective_from DESC, id LIMIT 200"
)


class PolicyRefused(ValueError):
    """Nothing was written. ``code`` is a short reason code (no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CreateRequest:  # pylint: disable=too-many-instance-attributes
    """One owner request for a new policy version."""

    owner_id: str
    accounts: tuple[str, ...] = field(repr=False)
    resources: tuple[str, ...]
    expected_epoch: int
    include_source_cancellations: bool = False
    pause_at_rows: int = ap.DEFAULT_PAUSE_AT_ROWS
    pause_at_corrections: int = ap.DEFAULT_PAUSE_AT_CORRECTIONS


@dataclass(frozen=True)
class PolicyChange:
    """Result of a create or revoke (ids and counts only)."""

    applied: bool
    policy_epoch: int
    policy_ids: tuple[str, ...]
    ended: int


def schema_versions(resource: str) -> tuple[str, str]:
    """(adapter, normalizer) versions the code emits today for ``resource``."""
    # pylint: disable=import-outside-toplevel
    from portfolio_utils.snaptrade_normalize import activity_types, types

    norm = (
        activity_types.NORMALIZER_VERSION
        if resource == "activities"
        else types.NORMALIZER_VERSION
    )
    return SNAPTRADE_ADAPTER_VERSION, norm


def validate(req: CreateRequest) -> None:
    """Shape checks before any SQL."""
    if not isinstance(req.owner_id, str) or not req.owner_id:
        raise PolicyRefused("invalid_owner")
    if not req.accounts or len(req.accounts) > MAX_ACCOUNTS:
        raise PolicyRefused("invalid_accounts")
    if len(set(req.accounts)) != len(req.accounts):
        raise PolicyRefused("invalid_accounts")
    for a in req.accounts:
        if not isinstance(a, str) or not _ID.fullmatch(a):
            raise PolicyRefused("invalid_accounts")
    if not req.resources or len(set(req.resources)) != len(req.resources):
        raise PolicyRefused("invalid_resources")
    if any(r not in ap.CONSENT_RESOURCE for r in req.resources):
        raise PolicyRefused("invalid_resources")
    if req.include_source_cancellations and "activities" not in req.resources:
        raise PolicyRefused("cancellations_need_activities")
    e = req.expected_epoch
    if isinstance(e, bool) or not isinstance(e, int) or e < 0:
        raise PolicyRefused("invalid_epoch")
    for v in (req.pause_at_rows, req.pause_at_corrections):
        try:
            ap._limit(v)  # pylint: disable=protected-access
        except ValueError:
            raise PolicyRefused("invalid_limit") from None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _check(cur: Any, database: str) -> None:
    try:
        _snap._check_session(cur, database)  # pylint: disable=protected-access
    except _snap.PublishRefused as exc:
        raise PolicyRefused(exc.code) from None


def _lock_epoch(cur: Any, owner_id: str) -> int:
    cur.execute(SQL_LOCK_EPOCH, (owner_id,))
    row = cur.fetchone()
    return int(row[0]) if row else 0


def _consent(cur: Any, owner_id: str) -> ap.Consent:
    cur.execute(SQL_CONSENTS, (owner_id, SOURCE_KIND))
    consents = ap._consents(cur.fetchall())  # pylint: disable=protected-access
    if len(consents) != 1:
        raise PolicyRefused("consent_not_active")
    return consents[0]


def _create_txn(  # pylint: disable=too-many-locals
    conn: Any,
    cur: Any,
    req: CreateRequest,
    at: datetime,
    schema: Callable[[str], tuple[str, str]],
) -> PolicyChange:
    cur.execute(_snap.SQL_ISOLATION)
    conn.begin()
    current = _lock_epoch(cur, req.owner_id)
    if current != req.expected_epoch:
        raise PolicyRefused("policy_epoch_changed")
    consent = _consent(cur, req.owner_id)
    for r in req.resources:
        if ap.CONSENT_RESOURCE[r] not in consent.resources:
            raise PolicyRefused("resource_not_consented")
    for a in req.accounts:
        cur.execute(SQL_ACCOUNT_LINKED, (req.owner_id, a, SOURCE_KIND))
        row = cur.fetchone()
        if not row or int(row[0]) < 1:
            raise PolicyRefused("account_not_included")
    epoch = current + 1
    naive = _snap._db_ts(at)  # pylint: disable=protected-access
    ids: list[str] = []
    ended = 0
    for a in req.accounts:
        for r in req.resources:
            adapter, normalizer = schema(r)
            binding = ap.PolicyBinding(
                source_kind=SOURCE_KIND,
                adapter_version=adapter,
                normalizer_version=normalizer,
                consent_policy_id=consent.id,
                pause_at_rows=req.pause_at_rows,
                pause_at_corrections=req.pause_at_corrections,
            ).to_json()
            modes = [ap.TOLERANCE_MODE]
            if r == "activities" and req.include_source_cancellations:
                modes.append(ap.CANCEL_MODE)
            cur.execute(SQL_SUPERSEDE, (naive, ap.ENDED_SUPERSEDED, req.owner_id, a, r))
            ended += max(int(cur.rowcount or 0), 0)
            for mode in modes:
                pid = str(uuid.uuid4())
                cur.execute(
                    SQL_INSERT_POLICY,
                    (pid, req.owner_id, a, r, mode, binding, naive, epoch),
                )
                ids.append(pid)
    cur.execute(SQL_INSERT_EPOCH, (req.owner_id, epoch, naive, REASON_CREATED))
    return PolicyChange(False, epoch, tuple(ids), ended)


def _revoke_txn(
    conn: Any, cur: Any, owner_id: str, version: int | None, at: datetime
) -> PolicyChange:
    cur.execute(_snap.SQL_ISOLATION)
    conn.begin()
    current = _lock_epoch(cur, owner_id)
    naive = _snap._db_ts(at)  # pylint: disable=protected-access
    if version is None:
        cur.execute(SQL_REVOKE_ALL, (naive, ap.ENDED_REVOKED, owner_id))
    else:
        cur.execute(SQL_REVOKE_VERSION, (naive, ap.ENDED_REVOKED, owner_id, version))
    ended = max(int(cur.rowcount or 0), 0)
    if ended == 0:
        raise PolicyRefused("nothing_to_revoke")
    epoch = current + 1
    cur.execute(SQL_INSERT_EPOCH, (owner_id, epoch, naive, REASON_REVOKED))
    return PolicyChange(False, epoch, (), ended)


def _run(conn: Any, database: str, apply: bool, body: Callable[[Any], PolicyChange]):
    cur = conn.cursor()
    try:
        _check(cur, database)
        change = body(cur)
        if apply:
            conn.commit()
        else:
            _snap._rollback(conn)  # pylint: disable=protected-access
    except BaseException:
        _snap._rollback(conn)  # pylint: disable=protected-access
        raise
    return PolicyChange(apply, change.policy_epoch, change.policy_ids, change.ended)


def create_policy_version(  # pylint: disable=too-many-arguments
    conn: Any,
    req: CreateRequest,
    *,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
    env: Mapping[str, str] | None = None,
    schema: Callable[[str], tuple[str, str]] = schema_versions,
) -> PolicyChange:
    """Create one policy version; refused unless auto-publish is enabled."""
    if not ap.enabled(env):
        raise PolicyRefused("auto_publish_disabled")
    validate(req)
    at = now()
    out = _run(
        conn, database, apply, lambda cur: _create_txn(conn, cur, req, at, schema)
    )
    logger.info(
        "auto publish policy created: rows=%d ended=%d applied=%s",
        len(out.policy_ids),
        out.ended,
        apply,
    )
    return out


def revoke_policy_version(  # pylint: disable=too-many-arguments
    conn: Any,
    owner_id: str,
    version: int | None,
    *,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
) -> PolicyChange:
    """End one version's open rows (``version=None``: all) and bump the epoch."""
    if version is not None and (
        isinstance(version, bool) or not isinstance(version, int) or version < 0
    ):
        raise PolicyRefused("invalid_version")
    at = now()
    out = _run(
        conn, database, apply, lambda cur: _revoke_txn(conn, cur, owner_id, version, at)
    )
    logger.info("auto publish policy revoked: rows=%d applied=%s", out.ended, apply)
    return out


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def list_policies(
    conn: Any, owner_id: str, *, database: str = PORTFOLIO_DATABASE
) -> dict[str, Any]:
    """Return the current epoch and the owner's auto rows (no values)."""
    cur = conn.cursor()
    try:
        _check(cur, database)
        cur.execute(SQL_EPOCH, (owner_id,))
        row = cur.fetchone()
        epoch = int(row[0]) if row else 0
        cur.execute(SQL_LIST, (owner_id,))
        rows = [
            {
                "policy_id": str(r[0]),
                "account_id": str(r[1]) if r[1] is not None else None,
                "resource": r[2],
                "mode": r[3],
                "effective_from": _iso(r[4]),
                "effective_to": _iso(r[5]),
                "ended_reason": r[6],
                "version": int(r[7]),
                "state": "active" if r[5] is None else "ended",
            }
            for r in cur.fetchall()
        ]
        _snap._rollback(conn)  # pylint: disable=protected-access
    except BaseException:
        _snap._rollback(conn)  # pylint: disable=protected-access
        raise
    return {"policy_epoch": epoch, "policies": rows}


class MySqlAutoPublishPolicyStore:
    """Owner store over ``openbb_portfolio`` as ``pdp_owner_control``."""

    def __init__(
        self,
        connect: Callable[[], Any] | None = None,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        self.database = database
        self._connect = connect or (lambda: default_connect(database, ENV_PREFIX))

    def _with(self, fn: Callable[[Any], Any]) -> Any:
        conn = self._connect()
        autocommit = getattr(conn, "autocommit", None)
        if callable(autocommit):
            autocommit(False)
        try:
            return fn(conn)
        finally:
            conn.close()

    def list(self, owner_id: str) -> dict[str, Any]:
        """See :func:`list_policies`."""
        return self._with(lambda c: list_policies(c, owner_id, database=self.database))

    def create(self, req: CreateRequest) -> PolicyChange:
        """See :func:`create_policy_version` (applied)."""
        return self._with(
            lambda c: create_policy_version(c, req, apply=True, database=self.database)
        )

    def revoke(self, owner_id: str, version: int | None) -> PolicyChange:
        """See :func:`revoke_policy_version` (applied)."""
        return self._with(
            lambda c: revoke_policy_version(
                c, owner_id, version, apply=True, database=self.database
            )
        )


__all__ = [
    "CreateRequest",
    "MySqlAutoPublishPolicyStore",
    "PolicyChange",
    "PolicyRefused",
    "create_policy_version",
    "list_policies",
    "revoke_policy_version",
]

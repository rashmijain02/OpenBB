"""MySQL :class:`ControlRepository` over ``openbb_portfolio`` (#1558).

Reads and writes ``connector_bindings``, ``consent_policies``,
``policy_epochs`` and ``connector_lifecycle_events`` (DDL: ``migrate_core``).
Parameterised SQL only; the target is resolved through
:func:`._migrate.resolve_target`, so only ``openbb_portfolio`` is accepted, and
every connection checks ``SELECT DATABASE()`` before use. A control change and
its epoch row commit in one transaction (rolled back on any error). Needs the
``pdp_owner_control`` grants (``privileges.md``); the worker reads epochs with
``pdp_sync_writer``'s SELECT. Datetimes are stored as naive UTC.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ._migrate import (
    PORTFOLIO_DATABASE,
    TargetMismatch,
    default_connect,
    resolve_target,
)
from .connector_control import Binding, ConsentRecord, PolicyChange


def _db_ts(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _py_ts(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class MySqlControlRepository:
    """:class:`ControlRepository` backed by ``openbb_portfolio``."""

    def __init__(
        self,
        connect: Callable[[str], Any] = default_connect,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        self.database = resolve_target(database)
        self._connect = connect

    def _open(self) -> Any:
        conn = self._connect(self.database)
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if not row or row[0] != self.database:
            conn.close()
            raise TargetMismatch("connected database does not match the target")
        return conn

    def _one(self, sql: str, params: tuple[Any, ...]) -> Any:
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            return cur.fetchone()
        finally:
            conn.close()

    def binding(self, owner_id: str, provider: str) -> Binding | None:
        """See :class:`ControlRepository`."""
        row = self._one(
            "SELECT id, owner_id, provider, state FROM connector_bindings "
            "WHERE owner_id = %s AND provider = %s ORDER BY id LIMIT 1",
            (owner_id, provider),
        )
        return Binding(*row) if row else None

    def active_consent(self, owner_id: str, provider: str) -> ConsentRecord | None:
        """See :class:`ControlRepository`."""
        row = self._one(
            "SELECT id, owner_id, provider, policy_version, approved_resources, "
            "approved_at, revoked_at, gate_ref, mode FROM consent_policies "
            "WHERE owner_id = %s AND provider = %s AND revoked_at IS NULL "
            "ORDER BY approved_at DESC LIMIT 1",
            (owner_id, provider),
        )
        if not row:
            return None
        resources = json.loads(row[4]) if isinstance(row[4], (str, bytes)) else row[4]
        return ConsentRecord(
            id=row[0],
            owner_id=row[1],
            provider=row[2],
            policy_version=row[3],
            approved_resources=tuple(resources or ()),
            approved_at=_py_ts(row[5]) or datetime.min.replace(tzinfo=timezone.utc),
            revoked_at=_py_ts(row[6]),
            gate_ref=row[7],
            mode=row[8],
        )

    def consent_version_exists(
        self, owner_id: str, provider: str, policy_version: str
    ) -> bool:
        """See :class:`ControlRepository`."""
        row = self._one(
            "SELECT 1 FROM consent_policies WHERE owner_id = %s AND provider = %s "
            "AND policy_version = %s LIMIT 1",
            (owner_id, provider, policy_version),
        )
        return row is not None

    def current_epoch(self, owner_id: str) -> int:
        """See :class:`ControlRepository`."""
        row = self._one(
            "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs WHERE owner_id = %s",
            (owner_id,),
        )
        return int(row[0]) if row else 0

    def commit_change(self, change: PolicyChange) -> int:
        """See :class:`ControlRepository` (one transaction)."""
        at = _db_ts(change.at)
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs "
                "WHERE owner_id = %s FOR UPDATE",
                (change.owner_id,),
            )
            row = cur.fetchone()
            epoch = int(row[0] if row else 0) + 1
            if change.revoke_active_consent:
                cur.execute(
                    "UPDATE consent_policies SET revoked_at = %s WHERE owner_id = %s "
                    "AND provider = %s AND revoked_at IS NULL",
                    (at, change.owner_id, change.provider),
                )
            if change.new_consent is not None:
                c = change.new_consent
                cur.execute(
                    "INSERT INTO consent_policies (id, owner_id, provider, "
                    "policy_version, mode, approved_resources, approved_at, "
                    "revoked_at, gate_ref) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        c.id,
                        c.owner_id,
                        c.provider,
                        c.policy_version,
                        c.mode,
                        json.dumps(list(c.approved_resources)),
                        _db_ts(c.approved_at),
                        None,
                        c.gate_ref,
                    ),
                )
            if change.binding_id and change.binding_state:
                cur.execute(
                    "UPDATE connector_bindings SET state = %s "
                    "WHERE id = %s AND owner_id = %s",
                    (change.binding_state, change.binding_id, change.owner_id),
                )
            if change.lifecycle is not None:
                e = change.lifecycle
                cur.execute(
                    "INSERT INTO connector_lifecycle_events (owner_id, binding_id, "
                    "`event`, actor, `at`, outcome_class) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (
                        e.owner_id,
                        e.binding_id,
                        e.event,
                        e.actor,
                        _db_ts(e.at),
                        e.outcome_class,
                    ),
                )
            cur.execute(
                "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class) "
                "VALUES (%s, %s, %s, %s)",
                (change.owner_id, epoch, at, change.reason_class),
            )
            conn.commit()
            return epoch
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

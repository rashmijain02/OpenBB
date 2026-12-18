"""MySQL :class:`ControlRepository` over ``openbb_portfolio`` (#1558).

Reads and writes ``connector_bindings``, ``consent_policies``,
``policy_epochs`` and ``connector_lifecycle_events`` (DDL: ``migrate_core``; its ``channel`` and
``reason_sha256`` columns: ``migrate_lifecycle_channel``, #1646).
Parameterised SQL only; the target is resolved through
:func:`._migrate.resolve_target`, so only ``openbb_portfolio`` is accepted, and
every connection checks ``SELECT DATABASE()`` before use. A control change and
its epoch row commit in one transaction (rolled back on any error).
:meth:`MySqlControlRepository.gate_snapshot` reads the epoch first with
``FOR SHARE`` (next-key locks on the owner's ``policy_epochs`` range, which
:meth:`~MySqlControlRepository.commit_change`'s ``FOR UPDATE`` waits on), then
the binding and consent, in one transaction: no control change can commit
between the epoch and the consent it stamps on a job. Needs the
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
from .connector_control import (
    Binding,
    ConsentRecord,
    ControlError,
    ControlSnapshot,
    LedgerAnchor,
    LifecycleEvent,
    PolicyChange,
    Tombstone,
)

_BINDING_SQL = (
    "SELECT id, owner_id, provider, state FROM connector_bindings "
    "WHERE owner_id = %s AND provider = %s ORDER BY id LIMIT 1"
)
_CONSENT_SQL = (
    "SELECT id, owner_id, provider, policy_version, approved_resources, "
    "approved_at, revoked_at, gate_ref, mode FROM consent_policies "
    "WHERE owner_id = %s AND provider = %s AND revoked_at IS NULL "
    "ORDER BY approved_at DESC LIMIT 1"
)
# #1711: one row by its unique key, revoked rows included (the probe decides).
CONSENT_FOR_VERSION_SQL = (
    "SELECT id, owner_id, provider, policy_version, approved_resources, "
    "approved_at, revoked_at, gate_ref, mode FROM consent_policies "
    "WHERE owner_id = %s AND provider = %s AND policy_version = %s LIMIT 1"
)
# FS-039 (#1580): DDL in ``migrate_erasure``; digests and ids only.
TOMBSTONES_SQL = (
    "SELECT id, owner_id, provider, binding_id, secret_ref_sha256, "
    "preview_sha256, erased_at FROM erasure_tombstones "
    "WHERE owner_id = %s AND provider = %s ORDER BY erased_at, id"
)
# #1637: DDL in ``migrate_erasure_hardening``; the owner's ledger tail anchor.
LEDGER_ANCHOR_SQL = (
    "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors WHERE owner_id = %s"
)
_EPOCH_SQL = "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs WHERE owner_id = %s"


def _db_ts(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _py_ts(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _consent(row: Any) -> ConsentRecord | None:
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


_LIFECYCLE_SQL = (
    "INSERT INTO connector_lifecycle_events (owner_id, binding_id, "
    "`event`, actor, `at`, outcome_class) VALUES (%s, %s, %s, %s, %s, %s)"
)
# #1646: needs ``migrate_lifecycle_channel``; only used when a channel or reason
# digest is set (the operator CLI), so the wizard routes work without it.
LIFECYCLE_CHANNEL_SQL = (
    "INSERT INTO connector_lifecycle_events (owner_id, binding_id, "
    "`event`, actor, `at`, outcome_class, channel, reason_sha256) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


_CHANNEL_COLUMN_SQL = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = 'connector_lifecycle_events' AND COLUMN_NAME = 'channel'"
)


def _insert_lifecycle(cur: Any, e: LifecycleEvent) -> None:
    row = (e.owner_id, e.binding_id, e.event, e.actor, _db_ts(e.at), e.outcome_class)
    if e.channel is None and e.reason_sha256 is None:
        cur.execute(_LIFECYCLE_SQL, row)
    else:
        cur.execute(LIFECYCLE_CHANNEL_SQL, (*row, e.channel, e.reason_sha256))


class MySqlControlRepository:
    """:class:`ControlRepository` backed by ``openbb_portfolio``."""

    def __init__(
        self,
        connect: Callable[[str], Any] = default_connect,
        database: str = PORTFOLIO_DATABASE,
        *,
        allowed: str = PORTFOLIO_DATABASE,
    ) -> None:
        # ``allowed`` lets the #1686 demo seeder name its synthetic schema up front.
        self.database = resolve_target(database, allowed)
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
        row = self._one(_BINDING_SQL, (owner_id, provider))
        return Binding(*row) if row else None

    def active_consent(self, owner_id: str, provider: str) -> ConsentRecord | None:
        """See :class:`ControlRepository`."""
        return _consent(self._one(_CONSENT_SQL, (owner_id, provider)))

    def consent_record_for(
        self, owner_id: str, provider: str, policy_version: str
    ) -> ConsentRecord | None:
        """Return the owner's row for ``provider`` and ``policy_version`` (#1711)."""
        return _consent(
            self._one(CONSENT_FOR_VERSION_SQL, (owner_id, provider, policy_version))
        )

    def gate_snapshot(self, owner_id: str, provider: str) -> ControlSnapshot:
        """See :class:`ControlRepository` (one locking-read transaction)."""
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute(_EPOCH_SQL + " FOR SHARE", (owner_id,))
            row = cur.fetchone()
            epoch = int(row[0]) if row else 0
            cur.execute(_BINDING_SQL, (owner_id, provider))
            row = cur.fetchone()
            binding = Binding(*row) if row else None
            cur.execute(_CONSENT_SQL, (owner_id, provider))
            consent = _consent(cur.fetchone())
            conn.commit()
            return ControlSnapshot(epoch, binding, consent)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def binding_secret_ref(self, owner_id: str, binding_id: str) -> str | None:
        """See :class:`ControlRepository` (a secret-store name, never a value)."""
        row = self._one(
            "SELECT secret_ref FROM connector_bindings WHERE id = %s AND owner_id = %s",
            (binding_id, owner_id),
        )
        return str(row[0]) if row else None

    def ledger_anchor(self, owner_id: str) -> LedgerAnchor | None:
        """See :class:`ControlRepository` (#1637 erasure-ledger tail anchor)."""
        row = self._one(LEDGER_ANCHOR_SQL, (owner_id,))
        return LedgerAnchor(int(row[0]), str(row[1])) if row else None

    def tombstones(self, owner_id: str, provider: str) -> tuple[Tombstone, ...]:
        """See :class:`ControlRepository` (FS-039 erasure tombstones)."""
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute(TOMBSTONES_SQL, (owner_id, provider))
            rows = cur.fetchall()
        finally:
            conn.close()
        return tuple(
            Tombstone(
                id=r[0],
                owner_id=r[1],
                provider=r[2],
                binding_id=r[3],
                secret_ref_sha256=r[4],
                preview_sha256=r[5],
                erased_at=_py_ts(r[6]) or datetime.min.replace(tzinfo=timezone.utc),
            )
            for r in rows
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

    def lifecycle_channel_present(self) -> bool:
        """Whether ``migrate_lifecycle_channel`` has added the ``channel`` column (#1646)."""
        return self._one(_CHANNEL_COLUMN_SQL, ()) is not None

    def current_epoch(self, owner_id: str) -> int:
        """See :class:`ControlRepository`."""
        row = self._one(_EPOCH_SQL, (owner_id,))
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
            current = int(row[0] if row else 0)
            if change.expected_epoch is not None and current != change.expected_epoch:
                raise ControlError("policy epoch changed", kind="conflict")
            epoch = current + 1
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
                if change.binding_expected_state is not None:
                    # Compare-and-set under the epoch lock taken above.
                    cur.execute(
                        "UPDATE connector_bindings SET state = %s "
                        "WHERE id = %s AND owner_id = %s AND state = %s",
                        (
                            change.binding_state,
                            change.binding_id,
                            change.owner_id,
                            change.binding_expected_state,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise ControlError("connector state changed", kind="conflict")
                else:
                    cur.execute(
                        "UPDATE connector_bindings SET state = %s "
                        "WHERE id = %s AND owner_id = %s",
                        (change.binding_state, change.binding_id, change.owner_id),
                    )
                if change.binding_secret_ref is not None:
                    cur.execute(
                        "UPDATE connector_bindings SET secret_ref = %s "
                        "WHERE id = %s AND owner_id = %s",
                        (change.binding_secret_ref, change.binding_id, change.owner_id),
                    )
                if change.binding_disconnected:
                    cur.execute(
                        "UPDATE connector_bindings SET disconnected_at = %s "
                        "WHERE id = %s AND owner_id = %s",
                        (at, change.binding_id, change.owner_id),
                    )
            if change.lifecycle is not None:
                _insert_lifecycle(cur, change.lifecycle)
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

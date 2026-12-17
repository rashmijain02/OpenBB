"""Additive migration: erasure tombstones and the eraser role (FS-039 #1580).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Runs after
``portfolio_publication``. It creates one append-only table:

* ``erasure_tombstones``: one row per confirmed local erasure (owner, provider,
  binding, SHA-256 of the secret-store name, preview hash, time). ``BEFORE
  UPDATE`` and ``BEFORE DELETE`` triggers refuse every change, so no role
  (eraser included) can remove a tombstone. ``UNIQUE (owner_id, binding_id)``.

Grants (text only, ``--emit-grants``; privileges.md "Erasure (#1580)"):

* **``pdp_eraser``** (new, dedicated; used only by the owner-confirmed erasure
  and the tombstone re-apply): the only role with ``DELETE``, and only on the
  SnapTrade-derived canonical tables listed in :data:`ERASER_DELETE_TABLES`,
  with column ``SELECT`` on keys and source markers only (no amounts). Its
  statements always filter by ``owner_id`` and ``source_kind = 'snaptrade'``
  (or ids selected that way); MySQL cannot restrict rows by grant, so this is
  enforced in ``erasure_mysql`` and tested. Column ``UPDATE`` on
  ``ingest_receipts (status)`` (mark ``erased``) and
  ``canonical_generations (effective_marker, superseded_at)`` (restore the
  previous non-SnapTrade generation as effective). ``SELECT, INSERT`` on the
  tombstones. Column ``SELECT`` on bindings (never ``secret_ref``), accounts
  (masked label) and links for the preview.
* ``pdp_publisher``, ``pdp_sync_writer``, ``pdp_owner_control``: column
  ``SELECT`` on the tombstones (the fences and the reconnect refusal).
* ``pdp_reader``, the AI service, FMP and widget principals: nothing.

The ``source_lineage`` immutability trigger refuses UPDATE only; DELETE by the
eraser is allowed. No ``GRANT OPTION``, no ``*.*``, no schema-wide grant.

Delete guards (#1580 review): a ``BEFORE DELETE`` trigger on every table in
:data:`ERASER_DELETE_TABLES` (:data:`DELETE_GUARDS`) refuses a row unless it is
provably SnapTrade-sourced: by its own ``source_kind``, its snapshot's, or the
receipt/snapshot of its generation; activities, transfer links and privacy
rows are refused while a non-SnapTrade source link remains. So even the eraser
cannot delete ``csv_import``, ``csv_legacy`` or ``manual`` facts.
``migrate_erasure_hardening`` (#1637) replaces the ``activities``,
``transfer_links`` and ``privacy_classifications`` guards with versions that
also require a SnapTrade link, so an activity with no source link is refused.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import ID, TS
from .migrate_facts import UUID_PK, _table
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_erasure"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
ROLE = "pdp_eraser"
DIGEST = "CHAR(64) CHARACTER SET ascii"
TOMBSTONES = "erasure_tombstones"

# Deletable tables and the only columns the eraser may read on them (keys and
# source markers: never an amount, price, quantity or label). Every row is
# selected by owner and SnapTrade source in ``erasure_mysql``.
_SNAP_CHILD = ("id", "owner_id", "snapshot_id")
ERASER_DELETE_TABLES: dict[str, tuple[str, ...]] = {
    "privacy_classifications": ("id", "owner_id", "subject_table", "subject_ref"),
    "source_lineage": (
        "id",
        "owner_id",
        "canonical_table",
        "canonical_ref",
        "source_kind",
        "receipt_id",
    ),
    "transfer_links": ("id", "owner_id", "out_activity_id", "in_activity_id"),
    "activity_source_links": (
        "id",
        "owner_id",
        "activity_id",
        "revision_id",
        "source_kind",
    ),
    "activity_revisions": ("id", "owner_id", "activity_id"),
    "activities": ("id", "owner_id", "account_id", "effective_revision_id"),
    "realized_lots": ("id", "owner_id", "generation_id"),
    "balances": _SNAP_CHILD,
    "position_snapshots": _SNAP_CHILD,
    "open_lot_snapshots": _SNAP_CHILD,
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
        "snapshot_id",
        "receipt_id",
        "effective_marker",
        "superseded_at",
    ),
    "account_snapshots": ("id", "owner_id", "account_id", "source_kind"),
}
ERASER_SELECT_COLUMNS = {
    "connector_bindings": ("id", "owner_id", "provider", "state"),
    "accounts": ("id", "owner_id", "masked_label"),
    "account_source_links": ("owner_id", "account_id", "source_kind", "binding_id"),
    "ingest_receipts": ("id", "owner_id", "source_kind", "status"),
}
TOMBSTONE_COLUMNS = (
    "id",
    "owner_id",
    "provider",
    "binding_id",
    "secret_ref_sha256",
    "preview_sha256",
    "erased_at",
)
READ_ROLES = ("pdp_publisher", "pdp_sync_writer", "pdp_owner_control")


def _build_tables() -> tuple[Table, ...]:
    return (
        _table(
            TOMBSTONES,
            UUID_PK,
            [
                "provider VARCHAR(32) CHARACTER SET ascii NOT NULL",
                # no FK: a tombstone must outlive (and be re-applicable to) any
                # binding row a backup restore brings back or drops
                f"binding_id {ID} NOT NULL",
                f"secret_ref_sha256 {DIGEST} NOT NULL",  # digest of a name
                f"preview_sha256 {DIGEST} NOT NULL",
                "erased_counts JSON NOT NULL",  # counts per table, never values
                f"erased_at {TS} NOT NULL",
            ],
            [f"UNIQUE KEY uq_{TOMBSTONES}_binding (owner_id, binding_id)"],
        ),
    )


def _build_triggers() -> tuple[Table, ...]:
    msg = f"{TOMBSTONES} is append-only: tombstones are never changed or removed"
    return tuple(
        trigger(
            f"trg_{TOMBSTONES}_b{event[0].lower()}",
            TOMBSTONES,
            event,
            f"    {signal(msg)}",
        )
        for event in ("UPDATE", "DELETE")
    )


# ---- delete guards: only SnapTrade-derived rows can ever be deleted ---------
# The DELETE grant cannot restrict rows, so these ``BEFORE DELETE`` triggers
# refuse any row that is not provably SnapTrade-sourced (defence in depth
# behind the owner/source filters in ``erasure_mysql``). CSV, legacy CSV and
# manual rows are refused for every account, the eraser included. They run as
# the migrator (definer), which phase 2 grants column SELECT on what they read.
SNAP = "'snaptrade'"


def _snap_snapshot(ref: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM account_snapshots s "  # noqa: S608
        f"WHERE s.id = {ref} AND s.source_kind = {SNAP})"
    )


def _snap_generation(ref: str) -> str:
    """Return SQL: the generation was built from a SnapTrade receipt or snapshot."""
    return (
        "EXISTS (SELECT 1 FROM canonical_generations g "  # noqa: S608
        "LEFT JOIN ingest_receipts r ON r.id = g.receipt_id "
        "LEFT JOIN account_snapshots s ON s.id = g.snapshot_id "
        f"WHERE g.id = {ref} AND (r.source_kind = {SNAP} OR s.source_kind = {SNAP}))"
    )


def _other_source_link(activity_ref: str) -> str:
    """Return SQL: the activity still has a non-SnapTrade source link."""
    return (
        "EXISTS (SELECT 1 FROM activity_source_links l "  # noqa: S608
        f"WHERE l.activity_id = {activity_ref} AND l.source_kind <> {SNAP})"
    )


def _snap_revision(ref: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM activity_revisions v "  # noqa: S608
        f"WHERE v.id = {ref} AND {_snap_generation('v.generation_id')})"
    )


# table -> condition that must hold for a row to be deletable
DELETE_GUARDS: dict[str, str] = {
    "account_snapshots": f"OLD.source_kind = {SNAP}",
    "activity_source_links": f"OLD.source_kind = {SNAP}",
    "source_lineage": f"OLD.source_kind = {SNAP}",
    "balances": _snap_snapshot("OLD.snapshot_id"),
    "position_snapshots": _snap_snapshot("OLD.snapshot_id"),
    "open_lot_snapshots": _snap_snapshot("OLD.snapshot_id"),
    "canonical_generations": (
        "EXISTS (SELECT 1 FROM ingest_receipts r "  # noqa: S608
        f"WHERE r.id = OLD.receipt_id AND r.source_kind = {SNAP}) OR "
        + _snap_snapshot("OLD.snapshot_id")
    ),
    "realized_lots": _snap_generation("OLD.generation_id"),
    "activity_revisions": _snap_generation("OLD.generation_id"),
    "activities": f"NOT {_other_source_link('OLD.id')}",
    # a transfer link goes with an erased (SnapTrade-only) activity on one side
    "transfer_links": (
        f"NOT {_other_source_link('OLD.out_activity_id')} OR "
        f"(OLD.in_activity_id IS NOT NULL AND "
        f"NOT {_other_source_link('OLD.in_activity_id')})"
    ),
    "privacy_classifications": (
        f"(OLD.subject_table = 'account_snapshots' AND "
        f"{_snap_snapshot('OLD.subject_ref')}) OR "
        f"(OLD.subject_table = 'activity_revisions' AND "
        f"{_snap_revision('OLD.subject_ref')}) OR "
        f"(OLD.subject_table = 'activities' AND "
        f"NOT {_other_source_link('OLD.subject_ref')})"
    ),
}

# What the guards read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    "account_snapshots": ("id", "source_kind"),
    "activity_source_links": ("activity_id", "source_kind"),
    "source_lineage": ("source_kind",),
    "balances": ("snapshot_id",),
    "position_snapshots": ("snapshot_id",),
    "open_lot_snapshots": ("snapshot_id",),
    "canonical_generations": ("id", "receipt_id", "snapshot_id"),
    "ingest_receipts": ("id", "source_kind"),
    "realized_lots": ("generation_id",),
    "activity_revisions": ("id", "generation_id"),
    "activities": ("id",),
    "transfer_links": ("out_activity_id", "in_activity_id"),
    "privacy_classifications": ("subject_table", "subject_ref"),
}


def _build_delete_guards() -> tuple[Table, ...]:
    return tuple(
        trigger(
            f"trg_{table}_erase_bd",
            table,
            "DELETE",
            f"    IF NOT ({cond}) THEN\n"
            f"        {signal(f'{table}: only SnapTrade-derived rows can be erased')}"
            "\n    END IF;",
        )
        for table, cond in DELETE_GUARDS.items()
    )


TABLES = _build_tables()
TRIGGERS = (*_build_triggers(), *_build_delete_guards())


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the dedicated eraser role."""
    return (
        "-- openbb_portfolio erasure grants (FS-039 #1580). Text only; owner "
        "applies after review.\n"
        f"CREATE ROLE IF NOT EXISTS '{ROLE}', 'pdp_publisher', 'pdp_sync_writer', "
        "'pdp_owner_control';"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): the only DELETE grants in the schema.

    ``DELETE`` goes to ``pdp_eraser`` alone, table by table
    (:data:`ERASER_DELETE_TABLES`); never ``GRANT OPTION``, ``*.*`` or a
    schema-wide grant. The fences read the tombstones by column.
    """
    lines = [
        "-- openbb_portfolio erasure per-table grants (FS-039 #1580). Run AFTER "
        "--apply.",
        f"GRANT SELECT, INSERT ON {DB}.{TOMBSTONES} TO '{ROLE}';",
    ]
    for table, cols in ERASER_DELETE_TABLES.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}), DELETE ON {DB}.{table} TO '{ROLE}';"
        )
    for table, cols in ERASER_SELECT_COLUMNS.items():
        lines.append(f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{ROLE}';")
    lines += [
        f"GRANT UPDATE (status) ON {DB}.ingest_receipts TO '{ROLE}';",
        f"GRANT UPDATE (effective_marker, superseded_at) ON "
        f"{DB}.canonical_generations TO '{ROLE}';",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO 'pdp_migrator';"
        )
    for role in READ_ROLES:
        lines.append(
            f"GRANT SELECT ({', '.join(TOMBSTONE_COLUMNS)}) ON {DB}.{TOMBSTONES} "
            f"TO '{role}';"
        )
    return "\n".join(lines)


def grants_sql() -> str:
    """Both phases (roles, then per-table grants)."""
    return roles_sql() + "\n" + table_grants_sql()


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

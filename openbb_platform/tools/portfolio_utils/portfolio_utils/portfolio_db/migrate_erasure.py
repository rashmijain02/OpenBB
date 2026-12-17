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


TABLES = _build_tables()
TRIGGERS = _build_triggers()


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

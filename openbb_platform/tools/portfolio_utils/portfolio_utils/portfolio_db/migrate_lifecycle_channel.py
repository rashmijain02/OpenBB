"""Additive migration: channel and reason digest on lifecycle events (#1646).

``connector_lifecycle_events`` records ``actor`` (``owner`` / ``system``) but
not how the owner acted. The operator CLI (:mod:`.connector_cli`, runbook G-3)
pauses, resumes and disconnects through the same :class:`ConnectorControl` as
the import-wizard routes, so its rows must say so:

* ``channel ENUM('owner_session','operator_cli') NULL``: ``operator_cli`` for
  the CLI. The wizard routes write NULL (they do not name the column, so they
  keep working whether or not this migration is applied); NULL with
  ``actor = 'owner'`` is an owner-session route, with ``actor = 'system'`` the
  system. ``owner_session`` is reserved for when the routes write it.
* ``reason_sha256 CHAR(64) NULL``: SHA-256 (lowercase hex) of the operator's
  reason text, never the text (it may name people or accounts); the operator
  keeps the reason file. A CHECK constraint admits only 64 hex digits.

One ``ALTER TABLE`` (atomic DDL on MySQL 8), guarded by the ``channel`` column's
presence in ``information_schema``, so a re-run is a no-op. No grants change:
``pdp_owner_control`` holds table-level ``SELECT, INSERT`` on the table
(``migrate_core.OWNER_APPEND_ONLY``), and ``pdp_migrator`` holds schema-level
``ALTER``. Existing rows keep NULL; nothing is backfilled.

**Order:** after ``portfolio_core``. Apply it before using the operator CLI's
``--apply``; without it the CLI's lifecycle INSERT fails (1054), the whole
control change rolls back (no epoch bump, no state change) and the CLI exits 1.

DRY RUN by default; ``--apply`` opt-in::

    python -m portfolio_utils.portfolio_db.migrate_lifecycle_channel          # dry run
    python -m portfolio_utils.portfolio_db.migrate_lifecycle_channel --apply
"""

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration
from .migrate_core import (
    MIGRATION_NAME as CORE_NAME,
    MIGRATION_VERSION as CORE_VERSION,
)

MIGRATION_NAME = "portfolio_lifecycle_channel"
MIGRATION_VERSION = "1"
TABLE = "connector_lifecycle_events"
COLUMNS = ("channel", "reason_sha256")

_COLUMN_EXISTS = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = %s AND COLUMN_NAME = %s"
)
ALTER = Table(
    f"{TABLE}.channel",
    f"ALTER TABLE {TABLE} "
    "ADD COLUMN channel ENUM('owner_session','operator_cli') NULL AFTER actor, "
    "ADD COLUMN reason_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL "
    "AFTER channel, "
    "ADD CONSTRAINT chk_lifecycle_reason_sha256 CHECK "
    "(reason_sha256 IS NULL OR reason_sha256 REGEXP '^[0-9a-f]{64}$')",
    (_COLUMN_EXISTS, (TABLE, "channel")),
)

MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(ALTER,),
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

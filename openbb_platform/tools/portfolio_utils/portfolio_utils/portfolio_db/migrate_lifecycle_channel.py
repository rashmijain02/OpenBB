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
  normalised reason text (CRLF to LF, NFC, stripped). The reason text is not
  stored, but an unsalted hash can confirm a guessed reason; the operator keeps
  the reason file. A CHECK constraint admits only 64 hex digits.

Two ``ALTER TABLE`` statements, each guarded by its own ``information_schema``
check so a re-run (or a re-run after only the first succeeded) is a no-op:

1. ``ADD COLUMN`` x2 with ``ALGORITHM=INSTANT`` (metadata only, no table copy),
   guarded by the ``channel`` column's presence in ``COLUMNS``.
2. ``ADD CONSTRAINT chk_lifecycle_reason_sha256 CHECK`` with ``ALGORITHM=COPY``,
   guarded by the constraint's presence in ``TABLE_CONSTRAINTS``. MySQL 8.4
   validates a new CHECK against every row and supports that only with the
   COPY algorithm (``INPLACE`` fails with 1845), so **this step copies the
   table** and blocks concurrent writes to it while it runs. The table is
   small (one row per owner control action); run it in the maintenance window.

No grants change:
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
CONSTRAINT = "chk_lifecycle_reason_sha256"
_CONSTRAINT_EXISTS = (
    "SELECT 1 FROM information_schema.TABLE_CONSTRAINTS WHERE "
    "CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = %s AND CONSTRAINT_NAME = %s "
    "AND CONSTRAINT_TYPE = 'CHECK'"
)
ALTER = Table(
    f"{TABLE}.channel",
    f"ALTER TABLE {TABLE} "
    "ADD COLUMN channel ENUM('owner_session','operator_cli') NULL AFTER actor, "
    "ADD COLUMN reason_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL "
    "AFTER channel, ALGORITHM=INSTANT",
    (_COLUMN_EXISTS, (TABLE, "channel")),
)
# COPY: MySQL 8.4 cannot add a CHECK in place (1845); see the module docstring.
CHECK = Table(
    f"{TABLE}.{CONSTRAINT}",
    f"ALTER TABLE {TABLE} "
    f"ADD CONSTRAINT {CONSTRAINT} CHECK "
    "(reason_sha256 IS NULL OR reason_sha256 REGEXP '^[0-9a-f]{64}$'), "
    "ALGORITHM=COPY",
    (_CONSTRAINT_EXISTS, (TABLE, CONSTRAINT)),
)

MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(ALTER, CHECK),
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

"""Additive migration: ``approval_policies`` uniqueness includes ``mode`` (#1618).

``portfolio_publication`` keys ``approval_policies`` on (owner, account scope,
resource, ``effective_from``). Without ``mode`` in the key, an
``auto_within_tolerance`` policy and a separate ``auto_source_cancellation``
policy (#1606) for the same resource had to use different start times. This
migration swaps the key, in ONE ``ALTER TABLE`` (atomic, so the table is never
without a unique key), for (owner, account scope, resource, ``mode``,
``effective_from``). The new key only relaxes the old one, so it can never fail
on existing rows. Same index name; the persister and publishers look policies
up by id, so no query changes.

Callers must resolve a policy by its explicit ``id``: after this migration a
``manual`` policy and an auto policy (or the two auto modes) can share (owner,
account scope, resource, ``effective_from``), so that tuple no longer names one
policy.

The guard skips the ALTER when ``uq_approval_policies`` already contains
``mode`` (``information_schema.STATISTICS``), so a re-run after a partial
failure is safe. No grant changes: ``pdp_migrator`` already holds ALTER and
INDEX. Owner-decision provenance (#1618 item 2) is ``migrate_owner_decisions``
(#1571), not this module.

DRY RUN by default. Runs AFTER ``portfolio_publication`` (``requires``)::

    python -m portfolio_utils.portfolio_db.migrate_policy_uniqueness          # dry run
    python -m portfolio_utils.portfolio_db.migrate_policy_uniqueness --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_policy_uniqueness"
MIGRATION_VERSION = "1"
TABLE = "approval_policies"
KEY = "uq_approval_policies"
KEY_COLUMNS = ("owner_id", "account_scope", "resource", "mode", "effective_from")

_KEY_HAS_COLUMN = (
    "SELECT 1 FROM information_schema.STATISTICS WHERE "
    "TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s "
    "AND COLUMN_NAME = %s"
)

TABLES = (
    Table(
        f"{TABLE}.{KEY}",
        f"ALTER TABLE {TABLE} DROP INDEX {KEY}, "
        f"ADD UNIQUE KEY {KEY} ({', '.join(KEY_COLUMNS)})",
        (_KEY_HAS_COLUMN, (TABLE, KEY, "mode")),
    ),
)

MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

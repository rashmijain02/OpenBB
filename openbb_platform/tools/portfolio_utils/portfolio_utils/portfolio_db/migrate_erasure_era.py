"""Additive migration: the erasure-era marker on the tombstone (#1751).

The read API's pre-#1643 erasure flag ``p`` (data-model 5.1, R1) is set when
an owner has a tombstone with no non-``backfill`` in-force interval at or
before its ``erased_at``. An erasure that leaves a chain with no generation
writes no ``erasure_restore`` interval (nothing to restore), so an owner whose
other intervals are all ``backfill`` rows kept ``p = 1`` after a fully recorded
erasure: spurious ``erased_revisions_omitted`` warnings and
``history_unavailable`` refusals (fail-closed, but noisy).

* **``erasure_tombstones.erasure_era``**
  ``ENUM('unproven','intervals') NOT NULL DEFAULT 'unproven'``, one
  ``ALTER TABLE ... ADD COLUMN ..., ALGORITHM=INSTANT`` (metadata only: no
  table copy, no row rewrite), guarded by the column's presence in
  ``information_schema.COLUMNS`` so a re-run is a no-op.

  - ``intervals``: the eraser (:mod:`.erasure_mysql`) proved, in the erasure
    transaction, that every generation it deletes had at least one in-force
    interval (each one is kept as an *erased* interval), so the erasure is
    fully visible to as-known-at reads. ``p`` ignores such a tombstone.
  - ``unproven`` (the default): every existing tombstone, a tombstone written
    by older eraser code, and an erasure that deleted a generation with no
    interval (for example one published before #1643 and not yet
    backfilled). ``p`` keeps the #1734 timing rule for these (fail-closed).
    Nothing back-fills old rows: whether an old erasure was recorded cannot be
    proven from the rows, so they stay ``unproven``.

* **Write-once.** ``trg_erasure_tombstones_bu`` (``migrate_erasure``) refuses
  every UPDATE of a tombstone, for every account, so the value is fixed at
  INSERT. This migration redeclares both append-only triggers of the table
  with their expected definitions (#1681, #1727): ``--apply`` first refuses
  any trigger on ``erasure_tombstones`` that no migration declares (#1727,
  #1754 allow-set: for example a ``BEFORE INSERT`` that rewrites
  ``NEW.erasure_era``), then verifies the stored definition, definer and
  ``sql_mode`` of each one, and only then adds the column. On a mismatch it
  exits 2 and changes nothing; the owner inspects the trigger.

Grants: phase 2 gives ``pdp_reader`` column ``SELECT (erasure_era)`` on the
tombstones (the read API's ``p`` query). ``pdp_eraser`` already holds
table-level ``SELECT, INSERT`` there and ``SELECT`` on
``canonical_generation_intervals``; ``pdp_migrator`` already holds the schema
``ALTER``. No UPDATE, no ``GRANT OPTION``, no ``*.*``.

**Order:** after ``portfolio_activity_lifecycle`` (which grants the reader
``SELECT (owner_id, erased_at)`` on the tombstones). Owner, after a backup:
``--emit-grants=roles``, ``--apply`` as ``pdp_migrator``,
``--emit-grants=tables``, then deploy the eraser and the read API together.
Code deployed before ``--apply`` fails closed: the eraser's tombstone INSERT
fails (1054) and the whole erasure rolls back; the read API's as-known-at
reads fail (1054, or 1143 before the phase-2 grant).

DRY RUN by default; ``--apply`` opt-in::

    python -m portfolio_utils.portfolio_db.migrate_erasure_era          # dry run
    python -m portfolio_utils.portfolio_db.migrate_erasure_era --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_erasure_era --apply
    python -m portfolio_utils.portfolio_db.migrate_erasure_era --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration
from .migrate_activity_lifecycle import (
    MIGRATION_NAME as LIFECYCLE_NAME,
    MIGRATION_VERSION as LIFECYCLE_VERSION,
)
from .migrate_core import DB
from .migrate_erasure import (
    TOMBSTONES,
    TRIGGERS as ERASURE_TRIGGERS,
)

MIGRATION_NAME = "portfolio_erasure_era"
MIGRATION_VERSION = "1"
COLUMN = "erasure_era"
DEFAULT = "unproven"
PROVEN = "intervals"
VALUES = (DEFAULT, PROVEN)
READER_ROLE = "pdp_reader"
MIGRATOR_ROLE = "pdp_migrator"

_COLUMN_EXISTS = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = %s AND COLUMN_NAME = %s"
)

# The append-only triggers (#1580) that make the column write-once, verified
# (not replaced) before the ALTER.
TOMBSTONE_TRIGGERS = tuple(
    t for t in ERASURE_TRIGGERS if t.expect is not None and t.expect.table == TOMBSTONES
)

_ENUM = ",".join(f"'{v}'" for v in VALUES)
ALTER = Table(
    "alter",
    f"ALTER TABLE {TOMBSTONES} ADD COLUMN {COLUMN} ENUM({_ENUM}) "
    f"CHARACTER SET ascii NOT NULL DEFAULT '{DEFAULT}' AFTER erased_at, "
    "ALGORITHM=INSTANT",
    (_COLUMN_EXISTS, (TOMBSTONES, COLUMN)),
)

TABLES = (*TOMBSTONE_TRIGGERS, ALTER)


def roles_sql() -> str:
    """Phase 1 text: only ensures the roles exist (no new migrator grant)."""
    return "\n".join(
        [
            "-- openbb_portfolio erasure-era marker (#1751). Text only; owner "
            "applies BEFORE --apply.",
            f"CREATE ROLE IF NOT EXISTS '{READER_ROLE}', '{MIGRATOR_ROLE}';",
        ]
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: the reader's ``p`` query reads the marker."""
    return "\n".join(
        [
            "-- openbb_portfolio erasure-era marker grants (#1751). Run AFTER "
            "--apply.",
            "-- the read API's pre-#1643 erasure flag p (the marker only, "
            "never erased_counts)",
            f"GRANT SELECT ({COLUMN}) ON {DB}.{TOMBSTONES} TO '{READER_ROLE}';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((LIFECYCLE_NAME, LIFECYCLE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

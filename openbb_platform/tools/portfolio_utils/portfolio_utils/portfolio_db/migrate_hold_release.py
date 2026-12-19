"""Additive migration: the owner can release a hold for the same hash (#1626).

Owner decision 2026-12-18 (option b): a hold is final for a candidate unless
the owner releases it for the same ref **and** the same reviewed hash. The
release is its own owner decision row, so ``reconciliation_decisions`` stays
append-only (the ``migrate_owner_decisions`` UPDATE trigger and the
``migrate_decision_immutability`` DELETE trigger are unchanged):

* ``outcome`` gains a fourth value, ``released``. ``ALTER TABLE ... MODIFY``
  appends it to the end of the ``ENUM`` with ``ALGORITHM=INSTANT`` (metadata
  only, no table copy, no row rewrite; existing values keep their index).
  Guarded by the column type, so a re-run is a no-op.
* ``trg_reconciliation_decisions_release_bi``, a ``BEFORE INSERT`` trigger,
  refuses a ``released`` row unless it is an owner row (``decided_by='owner'``)
  with an ``owner_review_sha256``, and unless the same owner has more holds
  (owner ``deferred`` rows) than releases on the same ref **with the same
  review hash**. So a release without a prior hold, with another hash, or of an
  already released hold is refused for every account; ``auto_policy`` can
  never write one (``pdp_reconciler``'s column INSERT cannot name the review
  column, and the trigger refuses any non-owner release anyway).
  Both counts are explicit locking reads (``FOR SHARE``, which needs only the
  column SELECT below), so two racing releases of one hold, even by direct
  SQL, serialize: the second waits for the first, then sees its release and
  is refused. Releases therefore never outnumber holds, and a later hold is
  never silently pre-released. (MySQL 8.4 already locks these trigger reads
  under an INSERT at READ COMMITTED and REPEATABLE READ; ``FOR SHARE`` states
  it rather than relying on that.)

The publishers (``publish/snapshots.py``, ``publish/activities.py``) and the
persister (``publish/decisions.py``) honour a release only for the exact
candidate hash it names (``snapshots.owner_hold_blocks``); a release row is
never an approval (``approval_not_accepted``). The owner-only write path is
``publish/owner_decisions.py`` (``action="release"``) as
``pdp_owner_reviewer``, whose column INSERT already covers ``outcome``: no
runtime role gets a new privilege.

The trigger body reads five columns of the table, so its definer
(``pdp_migrator``) needs column SELECT on them. The columns exist, so that
grant is phase 1 (``--emit-grants=roles``) and the owner applies it **before**
``--apply``: there is no window in which decision INSERTs fail with 1143.

Deploy order: ``--emit-grants=roles``, ``--apply``, then the code. Code that
writes a release before ``--apply`` fails closed (1265 data truncated / strict
mode refuses the unknown ENUM value; nothing is written).

DRY RUN by default; refuses the live FMP schemas and the mirror by name. Runs
AFTER ``portfolio_owner_decisions`` and ``portfolio_decision_immutability``
(``requires``)::

    python -m portfolio_utils.portfolio_db.migrate_hold_release                 # dry run
    python -m portfolio_utils.portfolio_db.migrate_hold_release --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_hold_release --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_decision_immutability import (
    MIGRATION_NAME as IMMUTABILITY_NAME,
    MIGRATION_VERSION as IMMUTABILITY_VERSION,
)
from .migrate_owner_decisions import (
    DB,
    MIGRATION_NAME as OWNER_DECISIONS_NAME,
    MIGRATION_VERSION as OWNER_DECISIONS_VERSION,
    TABLE,
)

MIGRATION_NAME = "portfolio_hold_release"
MIGRATION_VERSION = "1"
RELEASED = "released"
OUTCOMES = ("accepted", "rejected", "deferred", RELEASED)
RELEASE_TRIGGER = "trg_reconciliation_decisions_release_bi"
TRIGGER_COLUMNS = (
    "owner_id",
    "candidate_ref",
    "decided_by",
    "outcome",
    "owner_review_sha256",
)

_ENUM = ",".join(f"'{v}'" for v in OUTCOMES)
_OUTCOME_HAS_RELEASED = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = %s AND COLUMN_NAME = 'outcome' AND COLUMN_TYPE = %s"
)
ALTER = Table(
    "outcome_released",
    f"ALTER TABLE {TABLE} MODIFY COLUMN outcome ENUM({_ENUM}) NOT NULL, "
    "ALGORITHM=INSTANT",
    (_OUTCOME_HAS_RELEASED, (TABLE, f"enum({_ENUM})")),
)


def _count(outcome: str) -> str:
    # fixed DDL text, no external input
    return (
        f"(SELECT COUNT(*) FROM {TABLE} d WHERE d.owner_id = NEW.owner_id "  # noqa: S608
        "AND d.candidate_ref = NEW.candidate_ref AND d.decided_by = 'owner' "
        f"AND d.outcome = '{outcome}' "
        "AND d.owner_review_sha256 = NEW.owner_review_sha256 FOR SHARE)"
    )


def _body() -> str:
    return (
        f"    IF NEW.outcome = '{RELEASED}' THEN\n"
        "        IF NEW.decided_by <> 'owner' OR NEW.owner_review_sha256 IS NULL "
        "THEN\n"
        f"            {signal('a release is an owner decision bound to a review hash')}\n"
        "        END IF;\n"
        f"        IF {_count('deferred')} <= {_count(RELEASED)} THEN\n"
        f"            {signal('a release needs an unreleased owner hold of that hash')}\n"
        "        END IF;\n"
        "    END IF;"
    )


TABLES = (ALTER, trigger(RELEASE_TRIGGER, TABLE, "INSERT", _body()))


def roles_sql() -> str:
    """Phase 1 text, BEFORE ``--apply``: the trigger definer reads five columns."""
    return "\n".join(
        [
            "-- openbb_portfolio owner hold release (#1626). Text only; owner "
            "applies BEFORE --apply.",
            f"GRANT SELECT ({', '.join(TRIGGER_COLUMNS)}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    requires=(
        (OWNER_DECISIONS_NAME, OWNER_DECISIONS_VERSION),
        (IMMUTABILITY_NAME, IMMUTABILITY_VERSION),
    ),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

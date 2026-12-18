"""Additive migration: only the reconciler's column set makes an automatic decision (#1645).

``pdp_owner_control`` and ``pdp_owner_reviewer`` hold a column INSERT on
``reconciliation_decisions`` that includes ``decided_by``. Neither can name
``approval_policy_id``, so the #1606 auto trigger already refuses any
*non-deferred* ``auto_policy`` row from them. A *deferred* ``auto_policy`` row
needs no policy, so either owner role could insert one: an availability risk
only (it holds auto-publish for that ref until the owner's own hash-bound
acceptance releases it), but since #1626 such a row can never be deleted.

This migration adds ``trg_reconciliation_decisions_auto_cols_bi``, a second
``BEFORE INSERT`` trigger that refuses a ``decided_by='auto_policy'`` row whose
``tolerance`` is not a JSON object. ``tolerance`` is a column only
``pdp_reconciler`` may write (``RECONCILER_INSERT_COLUMNS``); the owner roles'
column grants (``OWNER_CONTROL_DECISION_COLUMNS``,
``OWNER_REVIEW_INSERT_COLUMNS``) leave it out, so naming it is a privilege error
(1143) and omitting it trips this trigger (1644). The #1606 persister always
writes it: every FS-027 engine decision carries ``tolerance_record(currency)``,
stored as a JSON object. Owner rows (``decided_by='owner'``) are not touched.

The body reads ``NEW.decided_by`` and ``NEW.tolerance``, so the trigger's
definer needs SELECT on both. The column already exists, so that grant is phase
1 (``--emit-grants=roles``) and the owner applies it **before** ``--apply``:
there is no window in which decision INSERTs fail with 1143.

DRY RUN by default. Runs AFTER ``portfolio_owner_decisions`` (``requires``),
which created the owner roles' column grants. The trigger is
``information_schema``-guarded, so a re-run is a no-op::

    python -m portfolio_utils.portfolio_db.migrate_auto_decision_guard            # dry run
    python -m portfolio_utils.portfolio_db.migrate_auto_decision_guard --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_auto_decision_guard --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration, signal, trigger
from .migrate_owner_decisions import (
    DB,
    MIGRATION_NAME as OWNER_DECISIONS_NAME,
    MIGRATION_VERSION as OWNER_DECISIONS_VERSION,
    TABLE,
)

MIGRATION_NAME = "portfolio_auto_decision_guard"
MIGRATION_VERSION = "1"
AUTO_COLUMNS_TRIGGER = "trg_reconciliation_decisions_auto_cols_bi"
# The column only pdp_reconciler's INSERT grant names.
RECONCILER_ONLY_COLUMN = "tolerance"


def _body() -> str:
    # fixed DDL text, no external input
    return (
        f"    IF NEW.decided_by = 'auto_policy' AND (NEW.{RECONCILER_ONLY_COLUMN} "
        f"IS NULL OR JSON_TYPE(NEW.{RECONCILER_ONLY_COLUMN}) <> 'OBJECT') THEN\n"
        f"        {signal('an auto_policy decision needs the reconciler tolerance')}\n"
        "    END IF;"
    )


TABLES = (trigger(AUTO_COLUMNS_TRIGGER, TABLE, "INSERT", _body()),)


def roles_sql() -> str:
    """Phase 1 text, BEFORE ``--apply``: the trigger definer reads two columns."""
    return "\n".join(
        [
            "-- openbb_portfolio auto-decision guard (#1645). Text only; owner "
            "applies BEFORE --apply.",
            f"GRANT SELECT (decided_by, {RECONCILER_ONLY_COLUMN}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    requires=((OWNER_DECISIONS_NAME, OWNER_DECISIONS_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

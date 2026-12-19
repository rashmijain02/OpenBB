"""Additive migration: a consent revocation is set once and never undone (#1677).

``pdp_owner_control`` holds column ``UPDATE (revoked_at)`` on
``consent_policies`` so the control plane can revoke consent
(``connector_control_mysql.commit_change``). Nothing stopped it from setting
``revoked_at`` back to NULL afterwards, which erases the revocation and brings
back the old consent's ``approved_resources`` (the publisher fence and the
auto-publish gate both read ``revoked_at``), or from re-dating a revocation.

``trg_consent_policies_revoked_bu`` (``BEFORE UPDATE``) lets ``revoked_at`` go
from NULL to a timestamp once. Once it is set, any UPDATE that changes it (to
NULL or to another timestamp) is refused with ``SIGNAL SQLSTATE '45000'``, for
every account (the owner roles, ``pdp_migrator``, an admin, root), mirroring
``trg_approval_policies_end_bu`` (#1578). Updates that leave ``revoked_at``
unchanged are not affected; ``revoked_at`` may also stay NULL. The control
plane only ever runs ``UPDATE ... SET revoked_at = ? WHERE ... AND revoked_at
IS NULL``, so it never hits the trigger. A new consent version is an INSERT
and is not affected either.

No trigger existed on ``consent_policies`` before this one, so there is no old
trigger to swap out. If one is ever replaced, create the new trigger before
dropping the old one (the ``migrate_erasure_hardening`` pattern), so the table
is never unguarded.

The body reads ``OLD.revoked_at`` and ``NEW.revoked_at``, so the definer
(``pdp_migrator``) needs ``SELECT (revoked_at)``. The column already exists, so
that grant is phase-1 text: apply ``--emit-grants=roles`` **before**
``--apply``; otherwise every UPDATE of ``consent_policies`` (consent
revocation included) fails with 1143 until it lands. There is no phase-2 text.

DRY RUN by default. Runs AFTER ``portfolio_core`` (``requires``). The trigger
is ``information_schema``-guarded, so a re-run is a no-op. Owner commands
(PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_consent_revocation_final           # dry run
    python -m portfolio_utils.portfolio_db.migrate_consent_revocation_final --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_consent_revocation_final --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration, signal, trigger
from .migrate_core import (
    DB,
    MIGRATION_NAME as CORE_NAME,
    MIGRATION_VERSION as CORE_VERSION,
)

MIGRATION_NAME = "portfolio_consent_revocation_final"
MIGRATION_VERSION = "1"
TABLE = "consent_policies"
COLUMN = "revoked_at"
UPDATE_TRIGGER = "trg_consent_policies_revoked_bu"
# what the trigger body reads as its definer
TRIGGER_READ_COLUMNS = (COLUMN,)


def _update_body() -> str:
    # fixed DDL text, no external input
    return (
        f"    IF OLD.{COLUMN} IS NOT NULL AND NOT (OLD.{COLUMN} <=> NEW.{COLUMN}) THEN\n"
        f"        {signal('a consent revocation is final: revoked_at is set once')}\n"
        "    END IF;"
    )


TABLES = (trigger(UPDATE_TRIGGER, TABLE, "UPDATE", _update_body()),)


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the trigger definer reads ``revoked_at``."""
    return "\n".join(
        [
            "-- openbb_portfolio consent revocation is final (#1677). Text only; "
            "owner applies BEFORE --apply.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator';",
            "-- the trigger's definer reads OLD/NEW revoked_at",
            f"GRANT SELECT ({', '.join(TRIGGER_READ_COLUMNS)}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

"""Grant-only migration: ``pdp_publisher`` never inserts a decision (#1670).

The first ``migrate_publication`` (#1551) granted ``pdp_publisher`` a
table-level ``INSERT`` on ``reconciliation_decisions``. #1606 dropped that line
(``pdp_reconciler`` became the only automated decision writer) but nothing
revoked it, so a database provisioned before #1606 still lets the publisher
write any decision column, including ``tolerance`` (#1645) and
``owner_review_sha256`` (#1626). The publishers only read decisions
(:mod:`~portfolio_utils.portfolio_db.publish.snapshots`,
:mod:`~portfolio_utils.portfolio_db.publish.activities`); the writers are
``pdp_reconciler``, ``pdp_owner_reviewer`` and ``pdp_owner_control``, each with
a column-restricted INSERT (``migrate_owner_decisions``).

The owner applies the role-phase text below. It is one idempotent statement:
``REVOKE IF EXISTS`` (MySQL 8.0.30+) warns instead of failing when the grant is
already gone (every database provisioned after #1606), and ``IGNORE UNKNOWN
USER`` when the role was never created. It removes only the table-level
``INSERT``; ``SELECT`` stays. There is no DDL: ``--apply`` as ``pdp_migrator``
only records the version row, after ``portfolio_publication`` (``requires``).

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_publisher_decision_revoke --emit-grants
    python -m portfolio_utils.portfolio_db.migrate_publisher_decision_revoke --apply

Then ``SHOW GRANTS FOR 'pdp_publisher'`` lists no ``INSERT`` on
``reconciliation_decisions``.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_publisher_decision_revoke"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = "reconciliation_decisions"
ROLE = "pdp_publisher"


def roles_sql() -> str:
    """Role-phase text: drop the legacy table-level INSERT (idempotent)."""
    return "\n".join(
        [
            "-- openbb_portfolio: pdp_publisher reads decisions, never writes them "
            "(#1670). Text only; owner applies.",
            f"REVOKE IF EXISTS INSERT ON {DB}.{TABLE} FROM '{ROLE}' "
            "IGNORE UNKNOWN USER;",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(),
    grants=roles_sql,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

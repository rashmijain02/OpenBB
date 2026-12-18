"""Grant-only migration: ``pdp_owner_control`` never inserts a binding (#1678).

Every ``migrate_core`` text before #1678 granted ``pdp_owner_control`` a
table-level ``INSERT`` on ``connector_bindings``, but no code inserts a binding
as that role: the control plane
(:mod:`~portfolio_utils.portfolio_db.connector_control_mysql`), the mapping
repository (:mod:`~portfolio_utils.portfolio_db.mapping_mysql`), the owner
policy store and the operator connector CLI only read bindings and update
``state``, ``secret_ref`` and ``disconnected_at``. The unused grant let the
control plane add a binding for any owner or provider; only
``trg_connector_bindings_bi`` (locked refs, #1630) guarded it. #1678 dropped it
from ``migrate_core``; this migration revokes it on existing databases.

The owner applies the role-phase text below. It is one idempotent statement:
``REVOKE IF EXISTS`` (MySQL 8.0.30+) warns instead of failing when the grant is
already gone (every database provisioned after #1678, or a re-run), and
``IGNORE UNKNOWN USER`` when the role was never created. It removes only the
table-level ``INSERT`` (and any column ``INSERT``, of which current code grants
none). ``SELECT`` and the column ``UPDATE (state, secret_ref,
disconnected_at)`` stay: on MySQL 8.4 a table-level ``REVOKE INSERT`` leaves
column ``UPDATE`` grants alone (the live test shows it), so unlike #1674 no
re-grant is needed. A legacy table-level ``UPDATE`` is #1674's job
(``migrate_owner_control_update_revoke``); the two apply in either order.
There is no DDL: ``--apply`` as ``pdp_migrator`` only records the version row,
after ``portfolio_core`` (``requires``).

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_owner_control_binding_insert_revoke --emit-grants
    python -m portfolio_utils.portfolio_db.migrate_owner_control_binding_insert_revoke --apply

Then the ``SHOW GRANTS FOR 'pdp_owner_control'`` line for ``connector_bindings``
lists no ``INSERT``.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration
from .migrate_core import (
    DB,
    MIGRATION_NAME as CORE_NAME,
    MIGRATION_VERSION as CORE_VERSION,
)

MIGRATION_NAME = "portfolio_owner_control_binding_insert_revoke"
MIGRATION_VERSION = "1"
TABLE = "connector_bindings"
ROLE = "pdp_owner_control"


def roles_sql() -> str:
    """Role-phase text: drop the unused table-level INSERT (idempotent)."""
    return "\n".join(
        [
            "-- openbb_portfolio: pdp_owner_control never inserts a binding "
            "(#1678). Text only; owner applies.",
            f"REVOKE IF EXISTS INSERT ON {DB}.{TABLE} FROM '{ROLE}' "
            "IGNORE UNKNOWN USER;",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(),
    grants=roles_sql,
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

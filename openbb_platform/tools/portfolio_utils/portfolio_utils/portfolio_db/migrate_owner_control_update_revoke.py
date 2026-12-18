"""Grant-only migration: ``pdp_owner_control`` updates named columns only (#1674).

The first ``migrate_core`` (#1551) granted ``pdp_owner_control`` table-level
``SELECT, INSERT, UPDATE`` on ``consent_policies``, ``connector_bindings`` and
``account_source_links`` (the old ``OWNER_MUTABLE`` list). #1611 narrowed the
text to ``SELECT, INSERT`` plus the column ``UPDATE`` in
:data:`~portfolio_utils.portfolio_db.migrate_core.OWNER_COLUMN_UPDATES`, but
nothing revoked the table-level ``UPDATE``. On a database provisioned before
#1611 the control plane could still clear ``consent_policies.revoked_at`` or
rewrite ``approved_at`` / ``approved_resources``, move a binding to another
owner or provider, or rewrite a source link's ``owner_id``, ``account_id`` or
``source_kind`` (the #1630 source-link fence).

``SELECT`` and ``INSERT`` stay: the legacy text granted exactly what current
``migrate_core`` grants. Only the table-level ``UPDATE`` differs, so only it is
revoked. No current code inserts into ``connector_bindings`` as
``pdp_owner_control``; that table-level ``INSERT`` is kept to match
``migrate_core`` and is tracked for narrowing in a follow-up.

Phase 2 text (after ``--apply``), per table: ``REVOKE IF EXISTS UPDATE ...
IGNORE UNKNOWN USER`` (MySQL 8.0.30+; does not fail when the role was never
created), then the column ``UPDATE`` from ``OWNER_COLUMN_UPDATES`` again. The
re-grant is required: on MySQL 8.4 a table-level ``REVOKE UPDATE`` also
silently drops the role's column ``UPDATE`` grants on that table, with no
warning, even on a database provisioned after #1611 (the live test shows it);
only the following ``GRANT`` restores them. Between the two the control plane
gets 1142/1143, and without the ``GRANT`` it could no longer revoke consent,
disconnect, close a link or take the mapping ``lock_owner`` read. Apply the
phase-2 text as one script that stops on the first error; if anything fails,
re-run the whole text. The end state is the same on every run. ``revoked_at``, ``connector_bindings.secret_ref``
and the link state columns stay writable by design (current grants; the #1630
triggers guard the ``secret_ref`` reset). There is no DDL:
``--apply`` as ``pdp_migrator`` only records the version row, after
``portfolio_core`` (``requires``).

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_owner_control_update_revoke --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_owner_control_update_revoke --apply
    python -m portfolio_utils.portfolio_db.migrate_owner_control_update_revoke --emit-grants=tables

Then the ``SHOW GRANTS FOR 'pdp_owner_control'`` lines for those three tables
contain no table-level ``UPDATE`` (only ``UPDATE (<columns>)``).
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
    OWNER_COLUMN_UPDATES,
)

MIGRATION_NAME = "portfolio_owner_control_update_revoke"
MIGRATION_VERSION = "1"
ROLE = "pdp_owner_control"
# the pre-#1611 OWNER_MUTABLE tables that now take column UPDATE only
TABLES = ("consent_policies", "connector_bindings", "account_source_links")


def roles_sql() -> str:
    """Phase 1 text: no new role (the core role, created if missing)."""
    return "\n".join(
        [
            "-- openbb_portfolio: pdp_owner_control updates named columns only "
            "(#1674). Text only; owner applies.",
            f"CREATE ROLE IF NOT EXISTS '{ROLE}';",
        ]
    )


def table_grants_sql() -> str:
    """Phase 2 text: drop the legacy table UPDATE, re-grant the column UPDATE."""
    lines = [
        "-- openbb_portfolio owner-control UPDATE narrowing (#1674). Run AFTER "
        "--apply.",
    ]
    for table in TABLES:
        cols = ", ".join(OWNER_COLUMN_UPDATES[table])
        lines.append(
            f"REVOKE IF EXISTS UPDATE ON {DB}.{table} FROM '{ROLE}' "
            "IGNORE UNKNOWN USER;"
        )
        lines.append(f"GRANT UPDATE ({cols}) ON {DB}.{table} TO '{ROLE}';")
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

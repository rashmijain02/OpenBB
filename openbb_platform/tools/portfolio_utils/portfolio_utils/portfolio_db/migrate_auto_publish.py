"""Additive migration: revocable, account-scoped auto-publish policies (FS-037, #1578).

Makes the policy-version rules of
:mod:`portfolio_utils.portfolio_db.policy.auto_publish` database rules on
``approval_policies``:

* adds ``ended_reason`` (``VARCHAR(40)``, nullable): why a row stopped
  (``revoked_by_owner``, ``superseded`` or ``paused:<exception class>``);
* ``trg_approval_policies_auto_bi`` refuses an auto-mode row without an
  explicit ``account_id`` (FR-034: a policy binds explicit accounts; an
  owner-wide auto policy is impossible) and a new row that is already ended;
* ``trg_approval_policies_end_bu`` lets an UPDATE do exactly one thing: end an
  open row, setting ``effective_to`` and ``ended_reason`` together. Every other
  column is frozen and an ended row is final, so a revoke or pause can never be
  undone by an UPDATE; re-enabling needs a new owner policy version;
* grants (phase 2): ``pdp_owner_control`` loses table-level UPDATE on
  ``approval_policies`` and keeps a column UPDATE on
  ``(effective_to, ended_reason)``; ``pdp_reconciler`` (the gate) gets the
  same column UPDATE, so it can pause a scope, and column SELECT on
  ``consent_policies`` to detect a permission or capability change. The
  definer (``pdp_migrator``) gets SELECT on the columns its triggers read.

DRY RUN by default. Runs AFTER ``portfolio_policy_uniqueness`` (``requires``):
a version writes a tolerance and a cancellation row with the same start. The
column add and both triggers are ``information_schema``-guarded, so a re-run
after a partial failure is safe. ``REVOKE IF EXISTS`` needs MySQL 8.0.30+.

Run ``--emit-grants=tables`` **immediately after** ``--apply``: until then the
trigger definer cannot read the new column and every policy INSERT or UPDATE
fails with 1143. No auto-publish is enabled by this migration (G4, #1581).

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_auto_publish           # dry run
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --apply
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_policy_uniqueness import (
    MIGRATION_NAME as UNIQUENESS_NAME,
    MIGRATION_VERSION as UNIQUENESS_VERSION,
)

MIGRATION_NAME = "portfolio_auto_publish"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = "approval_policies"
REASON_COLUMN = "ended_reason"
INSERT_TRIGGER = "trg_approval_policies_auto_bi"
UPDATE_TRIGGER = "trg_approval_policies_end_bu"
END_COLUMNS = ("effective_to", REASON_COLUMN)
# columns an UPDATE may never change
FROZEN_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "resource",
    "mode",
    "tolerance",
    "effective_from",
    "policy_epoch",
)
TRIGGER_READ_COLUMNS = (*FROZEN_COLUMNS, *END_COLUMNS)
CONSENT_COLUMNS = ("id", "owner_id", "provider", "approved_resources", "revoked_at")

_COLUMN_EXISTS = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE "
    "TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s"
)


def _insert_body() -> str:
    # fixed DDL text, no external input
    return (
        "    IF NEW.mode <> 'manual' AND NEW.account_id IS NULL THEN\n"
        f"        {signal('an auto approval policy binds an explicit account')}\n"
        "    END IF;\n"
        f"    IF NEW.effective_to IS NOT NULL OR NEW.{REASON_COLUMN} IS NOT NULL THEN\n"
        f"        {signal('a new approval policy starts open')}\n"
        "    END IF;"
    )


def _update_body() -> str:
    # fixed DDL text, no external input
    frozen = " OR ".join(f"NOT (OLD.{c} <=> NEW.{c})" for c in FROZEN_COLUMNS)
    return (
        f"    IF {frozen} THEN\n"
        f"        {signal('approval policy columns are frozen; only ending is allowed')}\n"
        "    END IF;\n"
        "    IF OLD.effective_to IS NOT NULL THEN\n"
        f"        {signal('an ended approval policy is final')}\n"
        "    END IF;\n"
        f"    IF NEW.effective_to IS NULL OR NEW.{REASON_COLUMN} IS NULL THEN\n"
        f"        {signal('ending an approval policy needs a time and a reason')}\n"
        "    END IF;"
    )


def _build() -> tuple[Table, ...]:
    return (
        Table(
            f"{TABLE}.{REASON_COLUMN}",
            f"ALTER TABLE {TABLE} ADD COLUMN {REASON_COLUMN} VARCHAR(40) NULL "
            "AFTER effective_to",
            (_COLUMN_EXISTS, (TABLE, REASON_COLUMN)),
        ),
        trigger(INSERT_TRIGGER, TABLE, "INSERT", _insert_body()),
        trigger(UPDATE_TRIGGER, TABLE, "UPDATE", _update_body()),
    )


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: no new role (existing roles get narrower grants)."""
    return (
        "-- openbb_portfolio auto-publish policies (#1578): no new role.\n"
        "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_owner_control', "
        "'pdp_reconciler';"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``."""
    end = ", ".join(END_COLUMNS)
    return "\n".join(
        [
            "-- openbb_portfolio auto-publish policy grants (#1578). Run AFTER "
            "--apply.",
            "-- the policy triggers' definer reads these columns",
            f"GRANT SELECT ({', '.join(TRIGGER_READ_COLUMNS)}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
            "-- the owner creates versions and may only end rows",
            f"REVOKE IF EXISTS UPDATE ON {DB}.{TABLE} FROM 'pdp_owner_control';",
            f"GRANT UPDATE ({end}) ON {DB}.{TABLE} TO 'pdp_owner_control';",
            "-- the gate pauses a scope (ends rows) and reads the active consent",
            f"GRANT UPDATE ({end}) ON {DB}.{TABLE} TO 'pdp_reconciler';",
            f"GRANT SELECT ({', '.join(CONSENT_COLUMNS)}) ON {DB}.consent_policies "
            "TO 'pdp_reconciler';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((UNIQUENESS_NAME, UNIQUENESS_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

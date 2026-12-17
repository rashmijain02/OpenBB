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
* ``trg_approval_policies_reason_bu`` fixes the ``ended_reason`` vocabulary:
  ``revoked_by_owner``, ``superseded`` or ``paused:<class>`` for exactly the
  gate's pausing classes, and a ``paused:*`` end only on an auto-mode row. The
  owner role and the gate role both hold the same column UPDATE and a trigger
  cannot tell them apart, so this is what stops the gate ending a manual row
  and keeps a pause distinguishable from an owner revoke by its reason;
* preflight: ``--apply`` refuses (exit 2, count only, nothing ended or
  altered) while any open auto-mode row has a NULL ``account_id``; the owner
  resolves those rows first. The dry run prints the check's SQL;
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

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator); run the roles phase
before ``--apply`` (it lets the migrator read the preflight columns)::

    python -m portfolio_utils.portfolio_db.migrate_auto_publish           # dry run
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --apply
    python -m portfolio_utils.portfolio_db.migrate_auto_publish --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Check, Migration, Table, run_migration, signal, trigger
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
REASON_TRIGGER = "trg_approval_policies_reason_bu"
AUTO_MODES = ("auto_within_tolerance", "auto_source_cancellation")
_AUTO_SQL = "(" + ", ".join(f"'{m}'" for m in AUTO_MODES) + ")"
# Literal on purpose (the migration imports no runtime code); a unit test pins
# them to policy.auto_publish (ENDED_REVOKED, ENDED_SUPERSEDED, PAUSING).
OWNER_REASONS = ("revoked_by_owner", "superseded")
PAUSE_REASONS = tuple(
    f"paused:{c}"
    for c in (
        "ambiguous_policy",
        "capability_change",
        "material_correction",
        "permission_change",
        "schema_change",
        "threshold_breach",
        "unversioned_policy",
    )
)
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

# preflight: an open auto row without an account would be owner-wide (FR-034)
SQL_OPEN_AUTO_WITHOUT_ACCOUNT = (
    f"SELECT COUNT(*) FROM {TABLE} WHERE mode IN {_AUTO_SQL} "  # noqa: S608
    "AND account_id IS NULL AND effective_to IS NULL"
)
PREFLIGHT_COLUMNS = ("owner_id", "account_id", "mode", "effective_to")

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


def _reason_body() -> str:
    # fixed DDL text, no external input
    def quoted(values: tuple[str, ...]) -> str:
        return ", ".join(f"'{v}'" for v in values)

    return (
        f"    IF NEW.{REASON_COLUMN} IN ({quoted(PAUSE_REASONS)}) THEN\n"
        f"        IF OLD.mode NOT IN {_AUTO_SQL} THEN\n"
        f"            {signal('only an auto approval policy can be paused')}\n"
        "        END IF;\n"
        f"    ELSEIF NEW.{REASON_COLUMN} IS NOT NULL AND NEW.{REASON_COLUMN} "
        f"NOT IN ({quoted(OWNER_REASONS)}) THEN\n"
        f"        {signal('unknown approval policy ended_reason')}\n"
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
        trigger(REASON_TRIGGER, TABLE, "UPDATE", _reason_body()),
    )


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: no new role; the migrator reads the preflight columns."""
    return "\n".join(
        [
            "-- openbb_portfolio auto-publish policies (#1578): no new role.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_owner_control', "
            "'pdp_reconciler';",
            "-- the --apply preflight counts open auto rows without an account",
            f"GRANT SELECT ({', '.join(PREFLIGHT_COLUMNS)}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
        ]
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
    checks=(Check("open_auto_policy_without_account", SQL_OPEN_AUTO_WITHOUT_ACCOUNT),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

"""Additive migration: owner-decision provenance on ``reconciliation_decisions`` (#1571).

Makes "only the owner path writes an owner decision" a database rule (#1618
item 2), and decisions immutable:

* adds ``owner_review_sha256`` (``CHAR(64)``, nullable): the hash of the
  candidate the owner reviewed. Only an owner row carries it;
* ``trg_reconciliation_decisions_owner_bi`` refuses an INSERT with
  ``decided_by='owner'`` and no review hash, or any other ``decided_by`` with
  one. The one exception is the account-mapping decision (#1611,
  ``discrepancy_class='account_mapping'``): it carries no review hash and must
  name a source account (``snaptrade:`` ref), never a publication candidate;
* ``trg_reconciliation_decisions_immutable_bu`` refuses every UPDATE: decisions
  are append-only for every account, including the owner's;
* grants (phase 2): ``pdp_reconciler`` loses table-level INSERT and gets a
  column-restricted INSERT on exactly the columns the #1606 persister writes,
  **without** ``owner_review_sha256``. It therefore cannot write an owner row:
  naming the column is a privilege error (1143), omitting it trips the trigger.
  ``pdp_owner_control`` loses table-level INSERT and UPDATE and gets a
  column-restricted INSERT without ``owner_review_sha256``,
  ``approval_policy_id`` or ``tolerance``: enough for the #1611 mapping
  repository's ``account_mapping`` rows, while the trigger refuses any other
  owner row from it (no review hash), so it cannot approve a sync batch.
  The new narrow role ``pdp_owner_reviewer`` (SELECT and a column-restricted
  INSERT on the table without ``approval_policy_id``/``tolerance``, SELECT on
  ``policy_epochs``, no UPDATE or DELETE) is the only owner-decision
  writer: :mod:`portfolio_utils.portfolio_db.publish.owner_decisions`, behind
  the import wizard's owner session and CSRF token.

A trigger cannot tell which account inserts (``CURRENT_USER()`` in a trigger is
its definer), so the column grant is what separates the two writers and the
trigger is what makes the column mandatory.

DRY RUN by default. Runs AFTER ``portfolio_publication`` (``requires``). The
column add and both triggers are ``information_schema``-guarded, so a re-run
after a partial failure is safe. ``REVOKE IF EXISTS`` needs MySQL 8.0.30+.

Run ``--emit-grants=tables`` and apply its text **immediately after**
``--apply``: until then the owner trigger's definer cannot read the new column
and every decision INSERT (the #1606 persister's too) fails with 1143.

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_owner_decisions           # dry run
    python -m portfolio_utils.portfolio_db.migrate_owner_decisions --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_owner_decisions --apply
    python -m portfolio_utils.portfolio_db.migrate_owner_decisions --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_facts import HASH
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
    OWNER_CONTROL_DECISION_COLUMNS,
    RECONCILER_INSERT_COLUMNS,
)

MIGRATION_NAME = "portfolio_owner_decisions"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = "reconciliation_decisions"
REVIEW_COLUMN = "owner_review_sha256"
REVIEW_COLUMN_NAME = f"{TABLE}.{REVIEW_COLUMN}"
OWNER_TRIGGER = "trg_reconciliation_decisions_owner_bi"
# Exactly the columns ``publish/owner_decisions.py`` inserts. No
# ``approval_policy_id`` or ``tolerance``: the reviewer cannot forge a
# non-deferred ``auto_policy`` acceptance (the auto trigger needs a policy).
OWNER_REVIEW_INSERT_COLUMNS = (
    "id",
    "owner_id",
    "candidate_ref",
    "compared_source_kind",
    "discrepancy_class",
    "outcome",
    "decided_by",
    "decided_at",
    "policy_epoch",
    REVIEW_COLUMN,
)
IMMUTABLE_TRIGGER = "trg_reconciliation_decisions_immutable_bu"
# The #1611 account-mapping decision: an owner row without a review hash, which
# names a source account (``mapping.source_key``), never a publication candidate.
MAPPING_CLASS = "account_mapping"
MAPPING_REF_PREFIX = "snaptrade:"

_COLUMN_EXISTS = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE "
    "TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s"
)


def _owner_body() -> str:
    # fixed DDL text, no external input
    return (
        f"    IF NEW.decided_by = 'owner' AND NEW.discrepancy_class = '{MAPPING_CLASS}'"
        " THEN\n"
        f"        IF NEW.{REVIEW_COLUMN} IS NOT NULL OR NEW.candidate_ref NOT LIKE "
        f"'{MAPPING_REF_PREFIX}%' THEN\n"
        f"            {signal('an account-mapping decision names a source account')}\n"
        "        END IF;\n"
        f"    ELSEIF NEW.decided_by = 'owner' AND NEW.{REVIEW_COLUMN} IS NULL THEN\n"
        f"        {signal('owner decision needs the owner review binding')}\n"
        "    END IF;\n"
        f"    IF NEW.decided_by <> 'owner' AND NEW.{REVIEW_COLUMN} IS NOT NULL THEN\n"
        f"        {signal('only an owner decision carries an owner review')}\n"
        "    END IF;"
    )


def _build() -> tuple[Table, ...]:
    return (
        Table(
            REVIEW_COLUMN_NAME,
            f"ALTER TABLE {TABLE} ADD COLUMN {REVIEW_COLUMN} {HASH} NULL "
            "AFTER policy_epoch",
            (_COLUMN_EXISTS, (TABLE, REVIEW_COLUMN)),
        ),
        trigger(OWNER_TRIGGER, TABLE, "INSERT", _owner_body()),
        trigger(
            IMMUTABLE_TRIGGER,
            TABLE,
            "UPDATE",
            f"    {signal('decisions are append-only: rows are never updated')}",
        ),
    )


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: the narrow owner-review role."""
    return (
        "-- openbb_portfolio owner-decision role (#1571). Text only; owner applies.\n"
        "CREATE ROLE IF NOT EXISTS 'pdp_owner_reviewer';"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: who may write which decision."""
    cols = ", ".join(RECONCILER_INSERT_COLUMNS)
    return "\n".join(
        [
            "-- openbb_portfolio owner-decision grants (#1571, #1618). Run AFTER "
            "--apply.",
            "-- the owner trigger's definer reads these columns",
            f"GRANT SELECT (candidate_ref, decided_by, discrepancy_class, "
            f"{REVIEW_COLUMN}) ON {DB}.{TABLE} TO 'pdp_migrator';",
            "-- the reconciler writes automatic rows only: no review column",
            f"REVOKE IF EXISTS INSERT ON {DB}.{TABLE} FROM 'pdp_reconciler';",
            f"GRANT INSERT ({cols}) ON {DB}.{TABLE} TO 'pdp_reconciler';",
            "-- reviewed owner decisions come from the owner-review path only; the",
            "-- control plane keeps a column INSERT for #1611 account-mapping rows",
            f"REVOKE IF EXISTS INSERT, UPDATE ON {DB}.{TABLE} "
            "FROM 'pdp_owner_control';",
            f"GRANT INSERT ({', '.join(OWNER_CONTROL_DECISION_COLUMNS)}) ON "
            f"{DB}.{TABLE} TO 'pdp_owner_control';",
            f"GRANT SELECT ON {DB}.{TABLE} TO 'pdp_owner_reviewer';",
            f"GRANT INSERT ({', '.join(OWNER_REVIEW_INSERT_COLUMNS)}) ON "
            f"{DB}.{TABLE} TO 'pdp_owner_reviewer';",
            f"GRANT SELECT ON {DB}.policy_epochs TO 'pdp_owner_reviewer';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

"""Additive migration: connector guards in ``openbb_portfolio`` (#1630).

Two follow-ups from the #1579 (pause, disconnect, reconnect) review:

* ``trg_connector_bindings_bu``: a BEFORE UPDATE trigger on
  ``connector_bindings`` that refuses resetting a locked ``secret_ref``
  (``locked:<ref>``, written by a local disconnect) back to the ref it locked.
  ``ConnectorControl.reconnect`` already refuses that, but someone running SQL
  directly as ``pdp_owner_control`` (which holds column UPDATE on
  ``secret_ref``) could bypass the app. The disconnect locks ``old[:64]``, so a
  locked suffix of exactly 64 characters also refuses any new name starting
  with it. The comparison uses the column collation (case-insensitive;
  ``ConnectorControl.reconnect`` casefolds to match). The message is fixed and
  carries no value.
* ``trg_connector_bindings_bi``: a BEFORE INSERT trigger that refuses a new
  row whose ``secret_ref`` is a ref a disconnect locked for the same owner and
  provider (an existing ``locked:<ref>`` row), so a fresh binding cannot
  reuse it either.
* Grants for the publishers' source-link fence (``publish/snapshots.py``
  ``_check_source_link``): column SELECT on ``account_source_links`` for
  ``pdp_publisher``, read ``FOR SHARE`` inside the publish transaction.

Phase 2 also grants ``pdp_migrator`` (the trigger definer) column SELECT on
``connector_bindings (owner_id, provider, secret_ref)``, the columns the
triggers read. ``secret_ref`` is a secret-store *name*, never a value. No
DELETE, no GRANT OPTION, no ``*.*``.

**Order:** apply this migration and its phase-2 grants BEFORE deploying the
publisher code that reads ``account_source_links``; without the grant every
connector publish fails closed (1143).

DRY RUN by default; ``--apply`` opt-in. Runs AFTER ``portfolio_core``::

    python -m portfolio_utils.portfolio_db.migrate_connector_guards       # dry run
    python -m portfolio_utils.portfolio_db.migrate_connector_guards --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_connector_guards --apply
    python -m portfolio_utils.portfolio_db.migrate_connector_guards --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the trigger DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration, signal, trigger
from .connector_control import LOCKED_SECRET_PREFIX
from .migrate_core import (
    DB,
    MIGRATION_NAME as CORE_NAME,
    MIGRATION_VERSION as CORE_VERSION,
)

MIGRATION_NAME = "portfolio_connector_guards"
MIGRATION_VERSION = "1"
# the app locks at most this many characters of the old name (connector_control)
LOCKED_NAME_MAX = 64
PUBLISHER_LINK_COLUMNS = (
    "owner_id",
    "account_id",
    "source_kind",
    "link_state",
    "active_marker",
)

_N = len(LOCKED_SECRET_PREFIX)
_LOCKED = f"SUBSTRING(OLD.secret_ref, {_N + 1})"
_LOCK_RULE = (
    f"    IF LEFT(OLD.secret_ref, {_N}) = '{LOCKED_SECRET_PREFIX}' AND "
    f"(NEW.secret_ref = {_LOCKED} OR (CHAR_LENGTH({_LOCKED}) = {LOCKED_NAME_MAX} "
    f"AND LEFT(NEW.secret_ref, {LOCKED_NAME_MAX}) = {_LOCKED})) THEN\n"
    f"        {signal('a locked secret_ref cannot be reset to the ref it locked')}\n"
    "    END IF;"
)
# a locked tombstone holds at most LOCKED_NAME_MAX chars of the old name
_INSERT_RULE = (
    "    IF EXISTS (SELECT 1 FROM connector_bindings WHERE owner_id = NEW.owner_id "
    "AND provider = NEW.provider AND secret_ref = "
    f"CONCAT('{LOCKED_SECRET_PREFIX}', LEFT(NEW.secret_ref, {LOCKED_NAME_MAX}))) "
    "THEN\n"
    f"        {signal('a new binding cannot use a locked secret_ref')}\n"
    "    END IF;"
)
TRIGGERS = (
    trigger("trg_connector_bindings_bu", "connector_bindings", "UPDATE", _LOCK_RULE),
    trigger("trg_connector_bindings_bi", "connector_bindings", "INSERT", _INSERT_RULE),
)


def roles_sql() -> str:
    """Phase 1 text: the roles this migration grants to (they already exist)."""
    return (
        "-- openbb_portfolio connector guards (#1630). Text only; owner applies "
        "after review.\n"
        "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_publisher';"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): trigger definer and publisher fence reads."""
    return "\n".join(
        [
            "-- openbb_portfolio connector guards per-table grants (#1630). Run "
            "AFTER --apply.",
            "-- trigger definer reads exactly these columns",
            f"GRANT SELECT (owner_id, provider, secret_ref) ON "
            f"{DB}.connector_bindings TO 'pdp_migrator';",
            "-- publisher source-link fence, read FOR SHARE in the publish txn",
            f"GRANT SELECT ({', '.join(PUBLISHER_LINK_COLUMNS)}) ON "
            f"{DB}.account_source_links TO 'pdp_publisher';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TRIGGERS,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

r"""Additive migration: the ``secret_ref`` pattern on binding UPDATE (#1726, G-7).

``trg_connector_bindings_bi_v2`` (#1710) refuses a new binding whose
``secret_ref`` does not match ``^[A-Za-z0-9._-]{1,64}\z``, but an UPDATE was
checked only by the app (``ConnectorControl.reconnect``). ``pdp_owner_control``
holds column UPDATE on ``secret_ref``, so direct SQL could write any name.

* **``trg_connector_bindings_bu_v2``** (``BEFORE UPDATE``) replaces
  ``trg_connector_bindings_bu`` (#1630; created first, then the old one
  dropped, so updates are never unguarded). With fixed, value-free messages it
  refuses, for every account including the administrator:

  - a changed ``secret_ref`` (compared byte for byte, so a case-only or
    ICU-folded change counts as a change) that neither matches the BI rule's
    pattern (``REGEXP_LIKE`` with ``'c'``, ``\z``: the control plane's
    ``connector_control.SECRET_REF_PATTERN``) nor is exactly the disconnect
    lock of the old value (``locked:`` + its first 64 characters, what
    ``ConnectorControl.disconnect`` writes);
  - resetting a locked ``secret_ref`` to the ref it locked (the #1630 rule,
    kept verbatim).

  An UPDATE that leaves ``secret_ref`` unchanged is not checked against the
  pattern, so a legacy row is still updatable (state, ``disconnected_at``).

Grants: none new. The definer ``pdp_migrator`` reads only ``secret_ref``
(``OLD``/``NEW``), granted by ``migrate_connector_guards`` phase 2;
``--emit-grants=roles`` repeats that idempotent column grant. No ``GRANT
OPTION``, no ``*.*``.

DRY RUN by default; ``--apply`` opt-in. Runs AFTER
``portfolio_connector_binding_creation``::

    python -m portfolio_utils.portfolio_db.migrate_connector_secret_ref_update
    python -m portfolio_utils.portfolio_db.migrate_connector_secret_ref_update --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_connector_secret_ref_update --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .connector_control import LOCKED_SECRET_PREFIX
from .migrate_connector_binding_creation import (
    MIGRATION_NAME as CREATION_NAME,
    MIGRATION_VERSION as CREATION_VERSION,
    SECRET_REF_SQL_PATTERN,
)
from .migrate_connector_guards import (
    _LOCK_RULE as LOCK_RULE,
    LOCKED_NAME_MAX,
)
from .migrate_core import DB

MIGRATION_NAME = "portfolio_connector_secret_ref_update"
MIGRATION_VERSION = "1"
TABLE = "connector_bindings"
OLD_TRIGGER = "trg_connector_bindings_bu"
NEW_TRIGGER = "trg_connector_bindings_bu_v2"
MESSAGE = "a changed secret_ref needs a valid name or its disconnect lock"

_SQL_PATTERN_LITERAL = SECRET_REF_SQL_PATTERN.replace("\\", "\\\\")
_LOCK_OF_OLD = (
    f"CONCAT('{LOCKED_SECRET_PREFIX}', LEFT(OLD.secret_ref, {LOCKED_NAME_MAX}))"
)

_BODY = "\n".join(
    [
        "    IF CAST(NEW.secret_ref AS BINARY) <> CAST(OLD.secret_ref AS BINARY)",
        f"        AND NOT (REGEXP_LIKE(NEW.secret_ref, '{_SQL_PATTERN_LITERAL}', "
        "'c') <=> 1)",
        "        AND NOT (CAST(NEW.secret_ref AS BINARY) <=> "
        f"CAST({_LOCK_OF_OLD} AS BINARY)) THEN",
        f"        {signal(MESSAGE)}",
        "    END IF;",
        LOCK_RULE,
    ]
)

TABLES = (
    # v2 first, then the old one dropped: updates are never unguarded
    trigger(NEW_TRIGGER, TABLE, "UPDATE", _BODY),
    Table(f"drop {OLD_TRIGGER}", f"DROP TRIGGER IF EXISTS {OLD_TRIGGER}"),
)


def roles_sql() -> str:
    """Phase 1 text: no new grant; repeats the definer's column read (idempotent)."""
    return "\n".join(
        [
            "-- openbb_portfolio secret_ref on binding UPDATE (#1726). Text only; "
            "owner applies BEFORE --apply.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator';",
            "-- trigger definer reads only secret_ref (granted by "
            "migrate_connector_guards)",
            f"GRANT SELECT (secret_ref) ON {DB}.{TABLE} TO 'pdp_migrator';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    requires=((CREATION_NAME, CREATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

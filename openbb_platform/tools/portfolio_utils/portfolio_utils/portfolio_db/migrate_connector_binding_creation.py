r"""Additive migration: one connector binding per owner and provider (#1710, G-7).

The control plane and the worker gate read a binding with ``WHERE owner_id = ?
AND provider = ? ORDER BY id LIMIT 1``, but ``uq_connector_bindings`` is
``(owner_id, provider, secret_ref)``. A second row with another ref was
accepted, and when its id sorted first it hid a ``paused`` or ``disconnected``
binding from the fetch gate (the publisher reads every row, so publication
stayed fenced). The binding-creation step (#1682, runbook section 2) checks
all of this by hand; this migration makes the database refuse it too, for
every account, the administrator included:

* **``uq_connector_bindings_owner_provider``** ``UNIQUE (owner_id, provider)``:
  race-free (two concurrent inserts cannot both pass a trigger's ``EXISTS``
  read). The preflight ``duplicate_owner_provider_bindings`` refuses
  ``--apply`` while any owner already has two rows for one provider (count
  only). The old key stays.
* **``trg_connector_bindings_bi_v2``** (``BEFORE INSERT``) replaces
  ``trg_connector_bindings_bi`` (#1630; created first, then the old one
  dropped, so inserts are never unguarded). With fixed, value-free messages
  it refuses a new row

  - whose ``state`` is not ``consent_required`` (NULL-safe): the owner's
    consent approval is what moves a binding to ``ready``;
  - whose ``secret_ref`` does not match ``^[A-Za-z0-9._-]{1,64}\z``
    (``REGEXP_LIKE`` with ``'c'``). ``\z``, not ``$``: MySQL's ``$`` also
    matches before a trailing newline. Case-sensitive, so ICU case folding
    cannot let a non-ASCII letter (KELVIN SIGN) match ``[A-Za-z]``. It is the
    control plane's ``connector_control.SECRET_REF_PATTERN``;
  - when any row exists for the same owner and provider, in any state (a
    replacement credential is a reconnect on the existing row, #1579). This
    gives the value-free message; the key above also holds under races, and
    its own 1062 message would name the owner;
  - whose ``secret_ref`` a disconnect locked (the #1630 rule, kept verbatim).

Grants (``--emit-grants=roles``, phase 1, **before** ``--apply``): the trigger
definer ``pdp_migrator`` gets column ``SELECT (owner_id, provider, secret_ref,
state)`` on ``connector_bindings``; ``state`` is new (the trigger reads
``NEW.state``), the others repeat ``migrate_connector_guards`` phase 2. The
columns exist, so there is no 1143 window; without the grant every binding
insert fails with 1143 (fail closed). No phase-2 grants, no ``GRANT OPTION``,
no ``*.*``. ``pdp_migrator`` already holds ALTER and INDEX for the key. No
post-backfill revoke (``migrate_activity_lifecycle``, ``migrate_generation_
intervals``) touches ``connector_bindings``.

DRY RUN by default; ``--apply`` opt-in. Runs AFTER ``portfolio_connector_guards``::

    python -m portfolio_utils.portfolio_db.migrate_connector_binding_creation
    python -m portfolio_utils.portfolio_db.migrate_connector_binding_creation --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_connector_binding_creation --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Check, Migration, Table, run_migration, signal, trigger
from .connector_control import SECRET_REF_PATTERN
from .migrate_connector_guards import (
    _INSERT_RULE as LOCKED_REF_RULE,
    MIGRATION_NAME as GUARDS_NAME,
    MIGRATION_VERSION as GUARDS_VERSION,
)
from .migrate_core import DB

MIGRATION_NAME = "portfolio_connector_binding_creation"
MIGRATION_VERSION = "1"
TABLE = "connector_bindings"
KEY = "uq_connector_bindings_owner_provider"
OLD_TRIGGER = "trg_connector_bindings_bi"
NEW_TRIGGER = "trg_connector_bindings_bi_v2"
INITIAL_STATE = "consent_required"
# \z: end of input only (MySQL/ICU ``$`` also matches before a final newline)
SECRET_REF_SQL_PATTERN = "^" + SECRET_REF_PATTERN + "\\z"
MIGRATOR_COLUMNS = ("owner_id", "provider", "secret_ref", "state")

_KEY_EXISTS = (
    "SELECT 1 FROM information_schema.STATISTICS WHERE "
    "TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s"
)
_SQL_PATTERN_LITERAL = SECRET_REF_SQL_PATTERN.replace("\\", "\\\\")

_BODY = "\n".join(
    [
        f"    IF NOT (NEW.state <=> '{INITIAL_STATE}') THEN",
        f"        {signal('a new binding must start in consent_required')}",
        "    END IF;",
        f"    IF NOT (REGEXP_LIKE(NEW.secret_ref, '{_SQL_PATTERN_LITERAL}', 'c') "
        "<=> 1) THEN",
        f"        {signal('a new binding needs a valid secret_ref name')}",
        "    END IF;",
        f"    IF EXISTS (SELECT 1 FROM {TABLE} WHERE owner_id = NEW.owner_id "
        "AND provider = NEW.provider) THEN",
        f"        {signal('one binding per owner and provider: reconnect instead')}",
        "    END IF;",
        LOCKED_REF_RULE,
    ]
)

TABLES = (
    Table(
        f"{TABLE}.{KEY}",
        f"ALTER TABLE {TABLE} ADD UNIQUE KEY {KEY} (owner_id, provider)",
        (_KEY_EXISTS, (TABLE, KEY)),
    ),
    # v2 first, then the old one dropped: inserts are never unguarded
    trigger(NEW_TRIGGER, TABLE, "INSERT", _BODY),
    Table(f"drop {OLD_TRIGGER}", f"DROP TRIGGER IF EXISTS {OLD_TRIGGER}"),
)

CHECKS = (
    Check(
        "duplicate_owner_provider_bindings",
        f"SELECT COUNT(*) FROM (SELECT owner_id, provider FROM {TABLE} "
        "GROUP BY owner_id, provider HAVING COUNT(*) > 1) AS d",
    ),
)


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the trigger definer's column reads."""
    return "\n".join(
        [
            "-- openbb_portfolio one binding per owner and provider (#1710). Text "
            "only; owner applies BEFORE --apply.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator';",
            "-- trigger definer reads exactly these columns (state is new)",
            f"GRANT SELECT ({', '.join(MIGRATOR_COLUMNS)}) ON {DB}.{TABLE} "
            "TO 'pdp_migrator';",
        ]
    )


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    requires=((GUARDS_NAME, GUARDS_VERSION),),
    checks=CHECKS,
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())

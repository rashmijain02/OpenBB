"""Additive migration: erasure-aware mirror guards (FS-039 #1580).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Requires
``source_mirror_001``. The source mirror is append-only: every table refuses
``DELETE`` by trigger. A confirmed local erasure (PRD 15.5 item 4) must remove a
binding's evidence, so this migration:

* adds ``source_erasures`` (``binding_id`` PK, tombstone id, time; ``BEFORE
  UPDATE`` / ``BEFORE DELETE`` refuse everything),
* replaces each binding-scoped table's ``BEFORE DELETE`` trigger with the same
  refusal **unless** the row's binding (directly, through its batch or through
  its sync run) has a ``source_erasures`` row. Committed batches and their
  children stay frozen for everything else,
* adds a second ``BEFORE INSERT`` trigger on every table with ``binding_id``
  refusing rows for an erased binding (no resurrection through the sync writer).

``source_payloads`` keeps its delete blocker: payload evidence is crypto-shredded
by the existing erasure ``UPDATE`` path (``ciphertext`` emptied, ``erased_at``
stamped), so the row stays as a tombstone (data-model ``erased_at``).
``source_instruments`` (provider reference, no account or binding) is unchanged.

Only ``pdp_eraser`` holds ``DELETE`` (phase 2 grants), so the trigger check is
defence in depth behind the grant. Replacing a trigger is ``DROP TRIGGER`` then
``CREATE TRIGGER`` (MySQL cannot alter one); between the two statements the
table has no delete trigger, but no role other than ``pdp_eraser`` can delete.

Owner commands (``PDP_MIRROR_DB_*`` set for the migrator)::

    python -m portfolio_utils.snaptrade_cache.migrate_mirror_erasure
    python -m portfolio_utils.snaptrade_cache.migrate_mirror_erasure --emit-grants=roles
    python -m portfolio_utils.snaptrade_cache.migrate_mirror_erasure --apply
    python -m portfolio_utils.snaptrade_cache.migrate_mirror_erasure --emit-grants=tables
"""

# CLI: prints are its output (DDL, names and counts only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

from ..portfolio_db import _migrate
from . import migrate_source_mirror as base

MIGRATION_VERSION = "mirror_erasure_001"
REQUIRES = base.MIGRATION_VERSION
ROLE = "pdp_eraser"
ERASURES = "source_erasures"
ID = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"

# Tables with a ``binding_id`` column (delete with the erasure, refuse inserts
# after it). Batches keep their committed-batch rule.
BINDING_TABLES = (
    "source_sync_runs",
    "source_snapshot_batches",
    "source_fetch_coverage",
    "source_connections",
    "source_accounts",
    "source_account_aliases",
    "source_transactions",
    "source_order_observations",
    "source_capabilities",
)
CHILD_TABLES = (
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
)
OBSERVATIONS = "source_payload_observations"
# Delete order for the eraser (children before parents).
DELETE_ORDER = (
    *CHILD_TABLES,
    OBSERVATIONS,
    "source_transactions",
    "source_order_observations",
    "source_capabilities",
    "source_account_aliases",
    "source_accounts",
    "source_connections",
    "source_fetch_coverage",
    "source_snapshot_batches",
    "source_sync_runs",
)

ERASURES_DDL = (
    f"CREATE TABLE IF NOT EXISTS {ERASURES} (\n"
    f"    binding_id {ID} NOT NULL PRIMARY KEY,\n"
    f"    tombstone_id {ID} NOT NULL,\n"
    "    erased_at DATETIME(6) NOT NULL,\n"
    "    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)\n"
    f") {base.ENGINE}"
)


def _erased(binding_expr: str) -> str:
    return (
        f"EXISTS (SELECT 1 FROM {ERASURES} e "  # noqa: S608
        f"WHERE e.binding_id = {binding_expr})"
    )


def _erased_via(parent: str, key: str) -> str:
    return (
        f"EXISTS (SELECT 1 FROM {parent} p JOIN {ERASURES} e "  # noqa: S608
        f"ON e.binding_id = p.binding_id WHERE p.id = OLD.{key})"
    )


def _committed(ref: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM source_snapshot_batches b "  # noqa: S608
        f"WHERE b.id = {ref}.batch_id AND b.committed_at IS NOT NULL)"
    )


def _body(cond: str, message: str) -> str:
    return f"    IF {cond} THEN\n        {base._signal(message)}\n    END IF;"


def delete_triggers() -> list[base.Statement]:
    """Return the replacement ``BEFORE DELETE`` triggers (same names as source_mirror_001)."""
    out: list[base.Statement] = []
    for table in BINDING_TABLES:
        if table == "source_snapshot_batches":
            cond = f"OLD.committed_at IS NOT NULL AND NOT {_erased('OLD.binding_id')}"
            msg = "committed batch is frozen"
        else:
            cond = f"NOT {_erased('OLD.binding_id')}"
            msg = f"{table} is append-only: rows are never removed"
        out.append(base._trigger(table, "DELETE", _body(cond, msg)))
    for table in CHILD_TABLES:
        cond = (
            f"{_committed('OLD')} AND NOT "
            f"{_erased_via('source_snapshot_batches', 'batch_id')}"
        )
        out.append(
            base._trigger(
                table,
                "DELETE",
                _body(cond, f"{table}: rows of a committed batch are frozen"),
            )
        )
    cond = f"NOT {_erased_via('source_sync_runs', 'sync_run_id')}"
    out.append(
        base._trigger(
            OBSERVATIONS,
            "DELETE",
            _body(cond, f"{OBSERVATIONS} is append-only: rows are never removed"),
        )
    )
    return out


def insert_guards() -> list[base.Statement]:
    """Extra ``BEFORE INSERT`` triggers: an erased binding takes no new rows."""
    out = []
    for table in BINDING_TABLES:
        name = f"trg_{table}_erased_bi"
        body = _body(_erased("NEW.binding_id"), f"{table}: binding was erased")
        _migrate.check_trigger_body(name, body)
        sql = (
            f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW\n"
            f"BEGIN\n{body}\nEND"
        )
        out.append(base.Statement("trigger", name, table, sql))
    return out


def erasure_table_triggers() -> list[base.Statement]:
    """``source_erasures`` itself never changes."""
    msg = f"{ERASURES} is append-only"
    return [
        base._trigger(ERASURES, event, f"    {base._signal(msg)}")
        for event in ("UPDATE", "DELETE")
    ]


def render_ddl() -> str:
    """Return the dry-run text, in apply order."""
    parts = [ERASURES_DDL + ";"]
    for st in erasure_table_triggers() + insert_guards():
        parts.append(f"DELIMITER //\n{st.sql}//\nDELIMITER ;")
    for st in delete_triggers():
        parts.append(f"DROP TRIGGER IF EXISTS {st.name};")
        parts.append(f"DELIMITER //\n{st.sql}//\nDELIMITER ;")
    return "\n\n".join(parts)


# ---- grants (text only) -----------------------------------------------------


def _role_grants() -> list[str]:
    return [f"CREATE ROLE IF NOT EXISTS '{ROLE}', 'pdp_migrator';"]


# What the new trigger bodies read as their definer (pdp_migrator): binding and
# batch/run keys only, plus every source_payloads column, which the existing
# payload-erasure UPDATE trigger compares (privileges.md G2 item: the migrator
# account is owner-operated, used only for applies, #1703; ciphertext is encrypted).
MIGRATOR_COLUMNS: dict[str, tuple[str, ...]] = {
    ERASURES: ("binding_id",),
    "source_sync_runs": ("id", "binding_id"),
    "source_snapshot_batches": ("id", "binding_id", "committed_at"),
    **{t: ("binding_id",) for t in BINDING_TABLES[2:]},
}
_PAYLOAD_TRIGGER_GRANT = "source_payloads"

# Eraser column SELECTs: keys only (DELETE ... WHERE needs them).
ERASER_COLUMNS: dict[str, tuple[str, ...]] = {
    **{t: ("id", "binding_id") for t in BINDING_TABLES},
    **{t: ("id", "batch_id") for t in CHILD_TABLES},
    OBSERVATIONS: ("id", "payload_id", "sync_run_id"),
}


def _table_grants() -> list[str]:
    s = base.TARGET_DATABASE
    out = [f"GRANT SELECT, INSERT ON {s}.{ERASURES} TO '{ROLE}';"]
    for table in DELETE_ORDER:
        cols = ", ".join(ERASER_COLUMNS[table])
        out.append(f"GRANT SELECT ({cols}), DELETE ON {s}.{table} TO '{ROLE}';")
    out += [
        f"GRANT SELECT (id, erased_at) ON {s}.source_payloads TO '{ROLE}';",
        f"GRANT UPDATE (ciphertext, erased_at) ON {s}.source_payloads TO '{ROLE}';",
    ]
    for table, cols in MIGRATOR_COLUMNS.items():
        out.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {s}.{table} TO 'pdp_migrator';"
        )
    out.append(f"GRANT SELECT ON {s}.{_PAYLOAD_TRIGGER_GRANT} TO 'pdp_migrator';")
    return out


def grant_statements(phase: str = "all") -> list[str]:
    """GRANT text (never executed): ``roles`` phase 1, ``tables`` phase 2."""
    if phase == "roles":
        return _role_grants()
    if phase == "tables":
        return _table_grants()
    return _role_grants() + _table_grants()


# ---- apply ------------------------------------------------------------------


def _apply(conn: Any, target: str) -> int:
    try:
        return _apply_checked(conn, target)
    except _migrate.TriggerMismatch as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2


def _apply_checked(conn: Any, target: str) -> int:
    cur = conn.cursor()
    cur.execute("SELECT DATABASE()")
    row = cur.fetchone()
    if not row or row[0] != target:
        print("refusing: connection resolved to another database", file=sys.stderr)
        return 2
    cur.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (REQUIRES,))
    if cur.fetchone() is None:
        print(f"refusing: {REQUIRES} is not applied", file=sys.stderr)
        return 2
    cur.execute(
        "SELECT 1 FROM schema_migrations WHERE version = %s", (MIGRATION_VERSION,)
    )
    if cur.fetchone() is not None:
        print(f"{MIGRATION_VERSION} is up to date: nothing to do")
        return 0
    # #1727: refuse undeclared triggers on the mirror tables before any DDL;
    # name-guarded triggers below are verified by definition, not just name.
    _migrate.refuse_unexpected_triggers(cur, base.declared_triggers())
    cur.execute(ERASURES_DDL)
    identity: tuple[str, str] | None = None
    for st in erasure_table_triggers() + insert_guards():
        cur.execute(
            "SELECT 1 FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s",
            (st.name,),
        )
        if cur.fetchone() is None:
            cur.execute(st.sql)
        else:
            identity = identity or _migrate.session_identity(cur)
            base.verify_existing_trigger(cur, st, identity)
    replaced = 0
    for st in delete_triggers():
        cur.execute(f"DROP TRIGGER IF EXISTS {st.name}")
        cur.execute(st.sql)
        replaced += 1
    cur.execute(
        "INSERT INTO schema_migrations (version) VALUES (%s)", (MIGRATION_VERSION,)
    )
    conn.commit()
    print(f"applied {MIGRATION_VERSION}: {replaced} delete triggers replaced")
    return 0


def run(
    argv: list[str] | None = None,
    connect: Callable[[str], Any] | None = None,
) -> int:
    """CLI entry point; ``connect(database)`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Erasure-aware mirror guards (dry run by default)."
    )
    parser.add_argument("--database", default=None)
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    parser.add_argument(
        "--emit-grants",
        nargs="?",
        const="all",
        default=None,
        choices=("all", "roles", "tables"),
    )
    args = parser.parse_args(argv)
    try:
        target = base.resolve_target(args.database)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.emit_grants == "all":
        print("-- phase 1/2: roles (run BEFORE --apply)")
        print("\n".join(grant_statements("roles")))
        print("-- phase 2/2: per-table grants (run AFTER --apply)")
        print("\n".join(grant_statements("tables")))
        return 0
    if args.emit_grants:
        print("\n".join(grant_statements(args.emit_grants)))
        return 0
    print(f"target database: {target}")
    print(render_ddl())
    if not args.apply:
        print("dry run: nothing executed (add --apply to create the objects)")
        return 0
    try:
        base.check_settings(target)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not args.yes:
        typed = input(f"type the database name to apply to {target}: ")
        if typed.strip() != target:
            print("aborted: database name did not match")
            return 2
    conn = None
    try:
        conn = (connect or base.connect)(target)
        return _apply(conn, target)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(run())

"""One-off operator script: redact pre-#1714 raw rollback reasons (#1740).

Before #1714 the owner rollback route stored the reason text itself in
``pointer_rollback_decisions.reason`` (older operator CLI rows may too). Rows
written since keep only ``sha256:<hex>`` of the normalised reason. This script
rewrites every ``reason`` that is not already ``sha256:<64 hex>`` to
``sha256:<hex>`` of :func:`operator_auth.normalise_reason` of it, the value the
CLI and the route would store today for the same reason. It prints counts
only, never a reason, an id or a hash.

**Append-only exception (documented, owner-approved by running this).** The
table is append-only: ``trg_pointer_rollback_decisions_bu`` refuses every
UPDATE. With ``--apply`` the script, as the migrator (``PDP_PORTFOLIO_DB_*``,
the trigger's definer):

1. checks that the trigger is exactly the one ``migrate_pointer_rollback``
   creates (statement, timing, event, table, definer = ``CURRENT_USER()`` and
   ``SQL_MODE`` = the session's, the same checks as ``_migrate`` (#1727)); a
   missing trigger is refused ``trigger_missing``, any other difference
   ``trigger_mismatch`` and a trigger on the table that no portfolio_db
   migration declares ``trigger_unexpected``, all before any change;
2. ``DROP TRIGGER``, then one transaction that updates only ``reason`` on the
   raw rows (``WHERE id = %s AND reason NOT REGEXP '^sha256:[0-9a-f]{64}$'``),
   then commit (rollback on any error);
3. always re-creates the identical trigger on the same session (so it stores
   the session's definer and ``SQL_MODE``) and verifies it again
   (``trigger_restore_failed``, exit 1, if it cannot).

If the run is killed between ``DROP`` and ``CREATE``, a re-run refuses
``trigger_missing``; ``--restore-trigger`` then re-creates and verifies the
migration's exact trigger. It refuses ``trigger_present`` when any trigger of
that name exists, so it never replaces one, and ``trigger_unexpected`` as above.

**Run window.** Between steps 2 and 3 the trigger is absent, and it guards
every owner's and account's decisions, not only the rows being redacted. The
rollback role ``pdp_pointer_rollback`` has no UPDATE or DELETE privilege on the
table and ``BEFORE DELETE`` stays in place, but an admin or root session could
change a row unchecked. Run the script with no other admin or root session
open and the rollback route idle (import wizard stopped, no operator CLI
running). The script takes no table lock: ``LOCK TABLES`` would need an extra
privilege and does not cover the ``DROP``/``CREATE TRIGGER`` statements.

**``decision_sha256`` is left unchanged.** It is a SHA-256 over the decision
including the reason as written (``publish.pointer_rollback.decision_sha256``).
For a redacted row it still commits to the original decision, but it can no
longer be recomputed from the row (only by someone holding the original
reason). Nothing in the code recomputes it; the unique key ``(owner_id,
decision_sha256)`` is unaffected. Rows written since #1714 hash the
``sha256:<hex>`` form and stay recomputable.

**Privileges.** The migrator holds TRIGGER but no DML on this table. The owner
grants ``SELECT (id, reason), UPDATE (reason)`` to ``pdp_migrator`` for the run
and revokes them afterwards (``--emit-grants`` prints both)::

    python -m portfolio_utils.portfolio_db.redact_rollback_reasons --emit-grants
    python -m portfolio_utils.portfolio_db.redact_rollback_reasons          # counts
    python -m portfolio_utils.portfolio_db.redact_rollback_reasons --apply  # after a backup

The dry run connects and reads counts only; it writes nothing. Re-running
``--apply`` is a no-op once no raw reason is left (no DDL either).
"""

# CLI: prints are its output (counts and codes only, never reasons or credentials).
# SQL names are module constants (the migration's table); values are parameters.
# ruff: noqa: T201, S608

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

from . import migrate_pointer_rollback as mr
from ._migrate import (
    _TRIGGER_DEFINITION,
    MissingSettings,
    TargetRefused,
    UnexpectedTrigger,
    _db_error_types,
    _describe,
    _trigger_differences,
    declared_portfolio_triggers,
    default_connect,
    refuse_unexpected_triggers,
    resolve_target,
    session_identity,
)
from .operator_auth import normalise_reason

TABLE = mr.TABLE
TRIGGER = next(t for t in mr.TABLES if t.name == f"trg_{TABLE}_bu")
HASHED_PATTERN = "^sha256:[0-9a-f]{64}$"
_HASHED = re.compile(HASHED_PATTERN)

SQL_COUNT = f"SELECT COUNT(id) FROM {TABLE}"
SQL_RAW = f"SELECT id, reason FROM {TABLE} WHERE reason NOT REGEXP %s ORDER BY id"
SQL_UPDATE = f"UPDATE {TABLE} SET reason = %s WHERE id = %s AND reason NOT REGEXP %s"
_COLUMNS = "SELECT (id, reason), UPDATE (reason)"


def is_hashed(reason: str) -> bool:
    """Return True when ``reason`` is already ``sha256:<64 lowercase hex>``."""
    return bool(_HASHED.match(reason or ""))


def redacted(reason: str) -> str:
    """Return ``sha256:<hex>`` of the normalised reason (no refusal: legacy rows)."""
    text = normalise_reason(reason)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def grants_sql(database: str = mr.DB) -> str:
    """Owner-run text: the run's column grants and their revocation."""
    target = f"{database}.{TABLE}"
    return "\n".join(
        [
            "-- before the run (owner): the migrator reads and rewrites reason only",
            f"GRANT {_COLUMNS} ON {target} TO 'pdp_migrator';",
            "-- after the run (owner): take them back",
            f"REVOKE {_COLUMNS} ON {target} FROM 'pdp_migrator';",
        ]
    )


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _scalar(cur: Any, sql: str) -> Any:
    cur.execute(sql)
    row = cur.fetchone()
    return row[0] if row else None


def _trigger_row(cur: Any) -> tuple | None:
    cur.execute(_TRIGGER_DEFINITION, (TRIGGER.name,))
    return cur.fetchone()


def _refuse_unexpected(cur: Any) -> None:
    """Refuse ``trigger_unexpected`` for an undeclared trigger on the table (#1727)."""
    allowed = declared_portfolio_triggers().get(TABLE, frozenset()) | {TRIGGER.name}
    try:
        refuse_unexpected_triggers(cur, {TABLE: allowed})
    except UnexpectedTrigger:
        raise _Refused("trigger_unexpected") from None


def _check_trigger(cur: Any) -> None:
    """Refuse unless the trigger is the migration's (``_migrate`` checks, #1727)."""
    row = _trigger_row(cur)
    if row is None:
        # e.g. a hard kill between DROP and CREATE: see --restore-trigger
        raise _Refused("trigger_missing")
    definer, sql_mode = session_identity(cur)
    if _trigger_differences(row, TRIGGER.expect, definer, sql_mode):
        raise _Refused("trigger_mismatch")
    _refuse_unexpected(cur)


def _restore_missing(conn: Any, target: str) -> dict[str, Any]:
    """Re-create the migration's exact trigger, only when it is missing."""
    cur = conn.cursor()
    if _scalar(cur, "SELECT DATABASE()") != target:
        raise _Refused("target_mismatch")
    if _trigger_row(cur) is not None:
        raise _Refused("trigger_present")
    _refuse_unexpected(cur)
    _restore_trigger(cur)
    return {"restored": True, "trigger": TRIGGER.name}


def _redact(conn: Any, target: str, apply: bool) -> dict[str, Any]:
    cur = conn.cursor()
    if _scalar(cur, "SELECT DATABASE()") != target:
        raise _Refused("target_mismatch")
    _check_trigger(cur)
    total = int(_scalar(cur, SQL_COUNT) or 0)
    cur.execute(SQL_RAW, (HASHED_PATTERN,))
    rows = [(r[0], str(r[1])) for r in cur.fetchall()]
    body: dict[str, Any] = {
        "applied": False,
        "rows": total,
        "raw_reasons": len(rows),
        "redacted": 0,
    }
    if not apply or not rows:
        if apply:
            body.update(applied=True, remaining_raw=0)
        return body
    cur.execute(f"DROP TRIGGER {TRIGGER.name}")
    done = 0
    try:
        try:
            for row_id, reason in rows:
                cur.execute(SQL_UPDATE, (redacted(reason), row_id, HASHED_PATTERN))
                done += int(cur.rowcount or 0)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        _restore_trigger(cur)
    cur.execute(SQL_RAW, (HASHED_PATTERN,))
    body.update(applied=True, redacted=done, remaining_raw=len(list(cur.fetchall())))
    return body


class _RestoreFailed(Exception):
    pass


def _restore_trigger(cur: Any) -> None:
    try:
        cur.execute(TRIGGER.ddl)
        _check_trigger(cur)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        raise _RestoreFailed(type(exc).__name__) from None


def run(  # pylint: disable=too-many-return-statements
    argv: list[str] | None = None,
    connect: Callable[[str], Any] = default_connect,
    out: Callable[[str], Any] = print,
) -> int:
    """CLI entry point: 0 ok, 2 refused, 1 failure. Prints one JSON object.

    ``connect(database)`` and ``out`` are injectable for tests.
    """
    parser = argparse.ArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.redact_rollback_reasons",
        description="Redact pre-#1714 raw rollback reasons to sha256:<hex> "
        "(#1740). Counts only; dry run unless --apply.",
    )
    parser.add_argument("--database", default=mr.DB)
    parser.add_argument("--apply", action="store_true", help="rewrite the reasons")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    parser.add_argument(
        "--restore-trigger",
        action="store_true",
        help="re-create the append-only trigger only if it is missing",
    )
    parser.add_argument(
        "--emit-grants", action="store_true", help="print the owner's GRANT/REVOKE"
    )
    args = parser.parse_args(argv)
    try:
        target = resolve_target(args.database, allowed=mr.DB)
    except TargetRefused:
        out(json.dumps({"refused": "target_refused"}))
        return 2
    if args.emit_grants:
        out(grants_sql(target))
        return 0
    if (args.apply or args.restore_trigger) and not args.yes:
        typed = input(f"type the database name to redact in {target}: ")
        if typed.strip() != target:
            out(json.dumps({"refused": "confirmation_mismatch"}))
            return 2
    try:
        conn = connect(target)
    except MissingSettings as exc:  # names the missing settings, no values
        out(json.dumps({"error": "missing_settings", "detail": str(exc)}))
        return 1
    except _db_error_types() as exc:
        out(json.dumps({"error": _describe(exc)}))
        return 1
    try:
        body = (
            _restore_missing(conn, target)
            if args.restore_trigger
            else _redact(conn, target, args.apply)
        )
        out(json.dumps(body, sort_keys=True))
        return 0
    except _Refused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    except _RestoreFailed:
        out(json.dumps({"error": "trigger_restore_failed", "trigger": TRIGGER.name}))
        return 1
    except _db_error_types() as exc:
        out(json.dumps({"error": _describe(exc)}))
        return 1
    finally:
        with contextlib.suppress(Exception):
            conn.close()


if __name__ == "__main__":
    raise SystemExit(run())

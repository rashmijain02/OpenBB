"""Shared helper for the dry-run-by-default ``openbb_portfolio`` migrations.

Reused by ``migrate_core`` (FS-011) and the fact/publication migrations
(FS-012a/b). API (kept small on purpose):

* :class:`Table` ``(name, ddl, guard=None)`` and :class:`Migration` ``(name,
  version, tables, grants=None, database="openbb_portfolio", table_grants=None,
  requires=())``. ``tables`` run in order, so list parents before children. A
  statement without a ``guard`` must be idempotent (``CREATE TABLE IF NOT
  EXISTS``). A non-idempotent statement (``ALTER TABLE ... ADD CONSTRAINT``,
  ``CREATE TRIGGER``) carries ``guard = (sql, params)``, an ``information_schema``
  query that returns a row when the object already exists; it is then skipped.
  :func:`fk_guard` and :func:`trigger` build the two kinds.
* A trigger built by :func:`trigger` also carries ``expect``
  (:class:`TriggerDefinition`). When its guard finds a trigger of that name,
  ``--apply`` compares the stored definition (``information_schema.TRIGGERS``:
  ``ACTION_STATEMENT`` whitespace-normalised, timing, event, table, and
  ``DEFINER`` against ``CURRENT_USER()``) and refuses (exit 2, version not
  recorded) on any difference, naming the trigger and the differing fields only
  (#1681). It never replaces the trigger itself: the owner inspects it
  (``SHOW CREATE TRIGGER``), drops it, and re-runs ``--apply``.
* ``requires``: ``(name, version)`` rows that must be in ``schema_migrations``;
  ``--apply`` aborts (exit 2) before any DDL when one is missing.
* ``checks``: :class:`Check` ``(code, sql)`` preflights; ``sql`` returns one
  count. ``--apply`` aborts (exit 2) before any DDL while a count is non-zero,
  reporting the code and the count only. The dry run prints each check's SQL.
* :func:`resolve_target` returns the database name or raises :class:`TargetRefused`.
  Only the migration's own database is accepted; the live FMP schemas and the
  source mirror are refused by name.
* :func:`run_migration` ``(migration, argv=None, connect=default_connect, out=print)``
  is the whole CLI. Flags: ``--database`` (default the allowed schema),
  ``--apply``, ``--yes``, ``--emit-grants[=roles|tables]``. Returns an exit code
  (0 ok, 2 refused or aborted, 1 failure incl. any database error, reported as
  class name and errno only).
* :func:`default_connect` ``(database, env_prefix="PDP_PORTFOLIO_DB_")`` reads
  ``<prefix>HOST/PORT/USER/PASSWORD`` only (no ``DB_*``/``MYSQL_*`` fallback);
  :class:`MissingSettings` if USER or PASSWORD is unset. TLS is mandatory:
  ``<prefix>TLS`` is ``required`` (default), ``verify`` (with ``<prefix>TLS_CA``)
  or ``disabled`` (loopback host only); see :mod:`portfolio_utils.db_tls` (#1610).
* :class:`Migration` takes an optional ``table_grants`` callable: ``grants`` is
  phase 1 (roles, migrator), ``table_grants`` phase 2 (per-table, after ``--apply``).

Behaviour: dry run (default) prints the target and DDL and never connects.
``--apply`` connects, checks ``SELECT DATABASE()`` equals the target before any
DDL, creates ``schema_migrations`` if needed, skips a migration whose
``(name, version)`` is already recorded, otherwise runs each ``CREATE TABLE IF NOT
EXISTS`` and records the version. ``--emit-grants`` prints the role GRANT text
only (``=roles`` phase 1, ``=tables`` phase 2, bare both, with headers). The
schema itself must already exist (owner creates it). This module never
imports ``openbb_fmp_cached`` and never prints host, user or password.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from ..db_tls import DbTlsError, tls_kwargs_from_env

PORTFOLIO_DATABASE = "openbb_portfolio"
MIRROR_DATABASE = "openbb_snaptrade_cache"
REFUSED_DATABASES = frozenset(
    {"openbb_fmp_cache_test", "openbb_fmp_cache", MIRROR_DATABASE, PORTFOLIO_DATABASE}
)

VERSION_TABLE = "schema_migrations"
VERSION_TABLE_DDL = f"""
CREATE TABLE IF NOT EXISTS {VERSION_TABLE} (
    name        VARCHAR(64)  CHARACTER SET ascii NOT NULL,
    version     VARCHAR(32)  CHARACTER SET ascii NOT NULL,
    applied_at  DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (name, version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()


class TargetRefused(ValueError):
    """The requested database is not an allowed migration target."""


class TargetMismatch(RuntimeError):
    """``SELECT DATABASE()`` returned something other than the target."""


class PreflightRefused(RuntimeError):
    """A :class:`Check` found rows the migration must not apply over."""


class MissingPrerequisite(RuntimeError):
    """A migration this one must run after has not been applied."""


class TriggerMismatch(RuntimeError):
    """A trigger with the expected name exists but its definition differs (#1681)."""


class TriggerDefinition(NamedTuple):
    """What an existing trigger must match; ``statement`` is ``BEGIN ... END``."""

    table: str
    timing: str
    event: str
    statement: str


class Table(NamedTuple):
    """One DDL statement: name, SQL, optional guard and expected trigger definition."""

    name: str
    ddl: str
    guard: tuple[str, tuple[str, ...]] | None = None
    expect: TriggerDefinition | None = None


_FK_EXISTS = (
    "SELECT 1 FROM information_schema.TABLE_CONSTRAINTS WHERE "
    "CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = %s AND CONSTRAINT_NAME = %s "
    "AND CONSTRAINT_TYPE = 'FOREIGN KEY'"
)
_TRIGGER_EXISTS = (
    "SELECT 1 FROM information_schema.TRIGGERS WHERE "
    "TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s"
)
_TRIGGER_DEFINITION = (
    "SELECT ACTION_STATEMENT, ACTION_TIMING, EVENT_MANIPULATION, "
    "EVENT_OBJECT_TABLE, DEFINER FROM information_schema.TRIGGERS WHERE "
    "TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s"
)


class Check(NamedTuple):
    """Preflight: ``sql`` returns one row with a count; non-zero refuses ``--apply``."""

    code: str  # short, value-free reason code
    sql: str


def fk_guard(table: str, constraint: str) -> tuple[str, tuple[str, ...]]:
    """Guard for ``ALTER TABLE <table> ADD CONSTRAINT <constraint> FOREIGN KEY``."""
    return (_FK_EXISTS, (table, constraint))


def trigger(
    name: str, table: str, event: str, body: str, timing: str = "BEFORE"
) -> Table:
    """Build a guarded ``<timing> <event>`` row trigger (``body`` is the BEGIN..END content).

    Triggers run as their definer (the migrator account), which therefore needs
    SELECT on every column the body reads, including ``OLD.``/``NEW.`` columns.
    """
    ddl = (
        f"CREATE TRIGGER {name} {timing} {event} ON {table} FOR EACH ROW\n"
        f"BEGIN\n{body}\nEND"
    )
    expect = TriggerDefinition(table, timing, event, f"BEGIN\n{body}\nEND")
    return Table(name, ddl, (_TRIGGER_EXISTS, (name,)), expect)


def _normalise(statement: str) -> str:
    """Collapse whitespace runs (MySQL keeps the body text as sent)."""
    return " ".join(statement.split())


def _trigger_differences(
    row: tuple | None, expect: TriggerDefinition, definer: str
) -> list[str]:
    """Names of the fields in which ``row`` differs from ``expect`` (no values)."""
    if row is None:
        return ["missing"]
    statement, timing, event, table, found_definer = (
        "" if v is None else str(v) for v in row
    )
    diffs = []
    if _normalise(statement) != _normalise(expect.statement):
        diffs.append("statement")
    if timing.upper() != expect.timing.upper():
        diffs.append("timing")
    if event.upper() != expect.event.upper():
        diffs.append("event")
    if table.lower() != expect.table.lower():
        diffs.append("table")
    if found_definer != definer:
        diffs.append("definer")
    return diffs


def _verify_trigger(
    cur: Any, name: str, expect: TriggerDefinition, definer: str
) -> None:
    """Refuse when an existing trigger's definition is not the expected one."""
    cur.execute(_TRIGGER_DEFINITION, (name,))
    diffs = _trigger_differences(cur.fetchone(), expect, definer)
    if diffs:
        raise TriggerMismatch(
            f"{name} exists but differs from this migration "
            f"({', '.join(diffs)}); inspect it with SHOW CREATE TRIGGER "
            f"{name}, then DROP TRIGGER {name} and re-run --apply"
        )


def signal(message: str) -> str:
    """``SIGNAL`` statement with a fixed, value-free message."""
    return f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{message}';"


@dataclass(frozen=True)
class Migration:
    """A named, versioned, ordered set of tables for one database."""

    name: str
    version: str
    tables: tuple[Table, ...]
    grants: Callable[[], str] | None = None
    database: str = PORTFOLIO_DATABASE
    table_grants: Callable[[], str] | None = None
    requires: tuple[tuple[str, str], ...] = ()  # (name, version) rows that must exist
    checks: tuple[Check, ...] = ()  # preflights run by --apply before any DDL


class MissingSettings(RuntimeError):
    """A required per-component connection setting is not set."""


def resolve_target(name: str, allowed: str = PORTFOLIO_DATABASE) -> str:
    """Return ``name`` if it is exactly ``allowed``; refuse anything else."""
    if name == allowed:
        return name
    if name in REFUSED_DATABASES:
        raise TargetRefused(f"refused: {name} is not a migration target here")
    raise TargetRefused(f"refused: only {allowed} may be migrated")


DEFAULT_ENV_PREFIX = "PDP_PORTFOLIO_DB_"


def default_connect(
    database: str,
    env_prefix: str = DEFAULT_ENV_PREFIX,
    *,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Open a pymysql connection from ``<env_prefix>HOST/PORT/USER/PASSWORD``.

    Per-component settings block (privileges.md section 5): never falls back to
    ``DB_*``, ``MYSQL_*`` or ``user_settings``. Lazy pymysql import, no fmp_cached.
    The settings come from ``environ`` when given, else ``os.environ``.
    """
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    env = os.environ if environ is None else environ
    user = env.get(f"{env_prefix}USER")
    password = env.get(f"{env_prefix}PASSWORD")
    missing = [
        f"{env_prefix}{n}" for n, v in (("USER", user), ("PASSWORD", password)) if not v
    ]
    if missing:
        raise MissingSettings("missing settings: " + ", ".join(missing))
    host = env.get(f"{env_prefix}HOST", "127.0.0.1")
    try:
        tls = tls_kwargs_from_env(env_prefix, host, env)
    except DbTlsError as exc:
        raise MissingSettings(f"{env_prefix}TLS: {exc.code}") from None
    return pymysql.connect(
        host=host,
        port=int(env.get(f"{env_prefix}PORT", "3306")),
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        connect_timeout=10,
        **tls,
    )


def version_table_grant_sql(database: str, user: str) -> str:
    """Owner-run SQL so ``user`` can read and record ``schema_migrations``.

    The version table must exist before it can be granted on, so the owner
    creates it (same DDL the migrator would run) and then grants SELECT, INSERT.
    """
    ddl = VERSION_TABLE_DDL.replace(
        f"EXISTS {VERSION_TABLE}", f"EXISTS {database}.{VERSION_TABLE}"
    )
    return (
        f"{ddl};\n" f"GRANT SELECT, INSERT ON {database}.{VERSION_TABLE} TO '{user}';"
    )


def _db_error_types() -> tuple[type[BaseException], ...]:
    try:
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    except ImportError:  # pragma: no cover
        return ()
    return (pymysql.MySQLError,)


def _describe(exc: BaseException) -> str:
    """Class name and errno only: server messages can carry user/host/values."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else "n/a"
    return f"database error: {type(exc).__name__} errno={code}"


def _apply(migration: Migration, target: str, conn: Any, out: Callable[[str], Any]):
    cur = conn.cursor()
    cur.execute("SELECT DATABASE()")
    row = cur.fetchone()
    if not row or row[0] != target:
        raise TargetMismatch("connected database does not match the target")
    cur.execute(VERSION_TABLE_DDL)
    for req_name, req_version in migration.requires:
        cur.execute(
            "SELECT 1 FROM schema_migrations WHERE name = %s AND version = %s",
            (req_name, req_version),
        )
        if cur.fetchone() is None:
            raise MissingPrerequisite(
                f"{req_name} {req_version} is not applied: apply it before "
                f"{migration.name}"
            )
    cur.execute(
        "SELECT 1 FROM schema_migrations WHERE name = %s AND version = %s",
        (migration.name, migration.version),
    )
    if cur.fetchone() is not None:
        out(f"{migration.name} {migration.version} already applied: nothing to do")
        return
    for check in migration.checks:
        cur.execute(check.sql)
        found = cur.fetchone()
        count = int(found[0]) if found and found[0] is not None else 0
        if count:
            raise PreflightRefused(
                f"{check.code}: {count} row(s); resolve them, then re-run"
            )
    definer: str | None = None
    for table in migration.tables:
        if table.guard is not None:
            cur.execute(*table.guard)
            if cur.fetchone() is not None:
                if table.expect is not None:
                    if definer is None:
                        cur.execute("SELECT CURRENT_USER()")
                        found = cur.fetchone()
                        definer = str(found[0]) if found else ""
                    _verify_trigger(cur, table.name, table.expect, definer)
                out(f"{table.name} already present")
                continue
        cur.execute(table.ddl)
        out(f"{table.name} ensured")
    cur.execute(
        "INSERT INTO schema_migrations (name, version) VALUES (%s, %s)",
        (migration.name, migration.version),
    )
    conn.commit()
    out(f"{migration.name} {migration.version} applied")


def run_migration(
    migration: Migration,
    argv: list[str] | None = None,
    connect: Callable[[str], Any] = default_connect,
    out: Callable[[str], Any] = print,
) -> int:
    """CLI entry point shared by every portfolio_db migration; see module doc."""
    parser = argparse.ArgumentParser(
        description=f"{migration.name} migration (dry run by default)."
    )
    parser.add_argument("--database", default=migration.database)
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    parser.add_argument(
        "--emit-grants",
        nargs="?",
        const="all",
        choices=("all", "roles", "tables"),
        help="print GRANT text only: roles (phase 1, before --apply), tables "
        "(phase 2, after --apply) or both (default)",
    )
    args = parser.parse_args(argv)

    try:
        target = resolve_target(args.database, allowed=migration.database)
    except TargetRefused as exc:
        out(str(exc))
        return 2
    if args.emit_grants:
        return _emit_grants(migration, args.emit_grants, out)
    out(f"target database: {target}")
    for table in migration.tables:
        if table.ddl.startswith("CREATE TRIGGER"):
            out(f"DELIMITER //\n{table.ddl}//\nDELIMITER ;")
        else:
            out(table.ddl + ";")
    for check in migration.checks:
        out(f"-- preflight {check.code} (--apply refuses while non-zero):")
        out(check.sql + ";")
    if not args.apply:
        out("dry run: nothing executed (add --apply to create the tables)")
        return 0
    if not args.yes:
        typed = input(f"type the database name to apply to {target}: ")
        if typed.strip() != target:
            out("aborted: database name did not match")
            return 2
    try:
        conn = connect(target)
    except (MissingSettings, *_db_error_types()) as exc:
        out(str(exc) if isinstance(exc, MissingSettings) else _describe(exc))
        return 1
    try:
        _apply(migration, target, conn, out)
        return 0
    except (
        TargetMismatch,
        MissingPrerequisite,
        PreflightRefused,
        TriggerMismatch,
    ) as exc:
        out(f"aborted: {exc}")
        return 2
    except _db_error_types() as exc:
        out(_describe(exc))
        return 1
    finally:
        conn.close()


def _emit_grants(migration: Migration, phase: str, out: Callable[[str], Any]) -> int:
    phase1 = migration.grants() if migration.grants else ""
    phase2 = migration.table_grants() if migration.table_grants else ""
    if phase == "roles":
        out(phase1)
    elif phase == "tables":
        out(phase2)
    elif not migration.table_grants:
        out(phase1)
    else:
        out("-- phase 1/2: roles and migrator grants (run BEFORE --apply)")
        out(phase1)
        out("-- phase 2/2: per-table grants (run AFTER --apply)")
        out(phase2)
    return 0

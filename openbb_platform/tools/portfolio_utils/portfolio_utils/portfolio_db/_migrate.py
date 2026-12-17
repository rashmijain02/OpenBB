"""Shared helper for the dry-run-by-default ``openbb_portfolio`` migrations.

Reused by ``migrate_core`` (FS-011) and the fact/publication migrations
(FS-012a/b). API (kept small on purpose):

* :class:`Table` ``(name, ddl)`` and :class:`Migration` ``(name, version, tables,
  grants=None, database="openbb_portfolio")``. ``tables`` are created in order, so
  list parents before children. DDL must be ``CREATE TABLE IF NOT EXISTS``.
* :func:`resolve_target` returns the database name or raises :class:`TargetRefused`.
  Only the migration's own database is accepted; the live FMP schemas and the
  source mirror are refused by name.
* :func:`run_migration` ``(migration, argv=None, connect=default_connect, out=print)``
  is the whole CLI. Flags: ``--database`` (default the allowed schema),
  ``--apply``, ``--yes``, ``--emit-grants``. Returns an exit code (0 ok, 2 refused
  or aborted, 1 failure).

Behaviour: dry run (default) prints the target and DDL and never connects.
``--apply`` connects, checks ``SELECT DATABASE()`` equals the target before any
DDL, creates ``schema_migrations`` if needed, skips a migration whose
``(name, version)`` is already recorded, otherwise runs each ``CREATE TABLE IF NOT
EXISTS`` and records the version. ``--emit-grants`` prints the role GRANT text
only. The schema itself must already exist (owner creates it). This module never
imports ``openbb_fmp_cached`` and never prints host, user or password.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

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


class MissingPrerequisite(RuntimeError):
    """A migration this one must run after has not been applied."""


class Table(NamedTuple):
    """One table: its name and its ``CREATE TABLE IF NOT EXISTS`` statement."""

    name: str
    ddl: str


@dataclass(frozen=True)
class Migration:
    """A named, versioned, ordered set of tables for one database."""

    name: str
    version: str
    tables: tuple[Table, ...]
    grants: Callable[[], str] | None = None
    database: str = PORTFOLIO_DATABASE
    requires: tuple[tuple[str, str], ...] = ()  # (name, version) rows that must exist


def resolve_target(name: str, allowed: str = PORTFOLIO_DATABASE) -> str:
    """Return ``name`` if it is exactly ``allowed``; refuse anything else."""
    if name == allowed:
        return name
    if name in REFUSED_DATABASES:
        raise TargetRefused(f"refused: {name} is not a migration target here")
    raise TargetRefused(f"refused: only {allowed} may be migrated")


def default_connect(database: str) -> Any:
    """Open a pymysql connection from ``DB_*`` env (lazy import, no fmp_cached)."""
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return pymysql.connect(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ.get("DB_USER", ""),
        password=os.environ.get("DB_PASSWORD", ""),
        database=database,
        charset="utf8mb4",
        connect_timeout=10,
    )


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
    for table in migration.tables:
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
        "--emit-grants", action="store_true", help="print role GRANT text only"
    )
    args = parser.parse_args(argv)

    try:
        target = resolve_target(args.database, allowed=migration.database)
    except TargetRefused as exc:
        out(str(exc))
        return 2
    if args.emit_grants:
        out(migration.grants() if migration.grants else "")
        return 0
    out(f"target database: {target}")
    for table in migration.tables:
        out(table.ddl + ";")
    if not args.apply:
        out("dry run: nothing executed (add --apply to create the tables)")
        return 0
    if not args.yes:
        typed = input(f"type the database name to apply to {target}: ")
        if typed.strip() != target:
            out("aborted: database name did not match")
            return 2
    conn = connect(target)
    try:
        _apply(migration, target, conn, out)
        return 0
    except (TargetMismatch, MissingPrerequisite) as exc:
        out(f"aborted: {exc}")
        return 2
    finally:
        conn.close()

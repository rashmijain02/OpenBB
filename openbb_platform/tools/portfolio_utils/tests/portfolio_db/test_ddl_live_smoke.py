"""Opt-in live DDL smoke test: mirror and canonical migrations (#1550, #1551-#1553).

The unit tests only assert SQL text. This test applies the real migrations to a
THROWAWAY MySQL 8 server and exercises triggers, constraints and grants. The
canonical migrations (core, facts, publication) run the owner's sequence: phase-1
grant text (``--emit-grants=roles``) as admin, ``--apply`` twice AS a user holding
only ``pdp_migrator``, then phase-2 text (``--emit-grants=tables``). It sets the
global ``log_bin_trust_function_creators=1`` on the throwaway server, because a
non-SUPER definer cannot create triggers while binary logging is on (owner
prerequisite, privileges.md). It is skipped unless a DSN is supplied:

    docker run -d --rm --name pdp-ddl-smoke -p 127.0.0.1:33999:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:33999' pytest -m integration \
        tests/portfolio_db/test_ddl_live_smoke.py

or set ``PDP_DDL_SMOKE_HOST`` / ``PDP_DDL_SMOKE_PORT`` / ``PDP_DDL_SMOKE_USER`` /
``PDP_DDL_SMOKE_PASSWORD``. The account needs CREATE/DROP on schemas, CREATE USER
and GRANT OPTION (root on the throwaway container).

Safety: the target must be a loopback host and must NOT be port 3306 (the usual
live MySQL). Anything else FAILS the test (it never falls back). The test creates
two uniquely named schemas and users and drops them at the end. No credentials
are printed or stored.

Socket opt-out: this folder's autouse ``_offline`` fixture blocks all sockets.
This module overrides it with a variant that keeps the block (and temp HOME and
dead ``DB_*``) but lets only ``127.0.0.1:<smoke port>`` through.
"""

# pylint: disable=redefined-outer-name,too-many-locals
# ruff: noqa: S105,S106,S608,D103,D102

from __future__ import annotations

import dataclasses
import json
import os
import socket
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse

import pymysql.connections
import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_activity_lifecycle,
    migrate_activity_supersession,
    migrate_core,
    migrate_erasure,
    migrate_erasure_era,
    migrate_erasure_hardening,
    migrate_erasure_lifecycle_guard,
    migrate_erasure_repoint,
    migrate_facts,
    migrate_generation_intervals,
    migrate_pointer_rollback,
    migrate_publication,
)
from portfolio_utils.snaptrade_cache import (
    migrate_mirror_erasure as mirror_erasure,
    migrate_source_mirror as mirror,
)

pytestmark = pytest.mark.integration  # registered in the repo pytest.ini

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
REFUSED_PORTS = {3306}


@dataclass(frozen=True)
class Smoke:
    """Validated throwaway-server settings."""

    host: str
    port: int
    user: str
    password: str


def _settings() -> Smoke | None:
    """Return validated settings, None when unset (skip), or fail when unsafe."""
    dsn = os.environ.get("PDP_DDL_SMOKE_DSN")
    if dsn:
        parsed = urlparse(dsn)
        host = parsed.hostname or ""
        port = parsed.port or 0
        user = unquote(parsed.username or "root")
        password = unquote(parsed.password or "")
    elif os.environ.get("PDP_DDL_SMOKE_PASSWORD"):
        host = os.environ.get("PDP_DDL_SMOKE_HOST", "127.0.0.1")
        port = int(os.environ.get("PDP_DDL_SMOKE_PORT", "0") or 0)
        user = os.environ.get("PDP_DDL_SMOKE_USER", "root")
        password = os.environ["PDP_DDL_SMOKE_PASSWORD"]
    else:
        return None
    if host not in LOOPBACK:
        pytest.fail("PDP_DDL_SMOKE target must be a loopback host")
    if port in REFUSED_PORTS or not 1024 <= port <= 65535:
        pytest.fail("PDP_DDL_SMOKE port is refused (never 3306, must be set)")
    return Smoke(host, port, user, password)


@pytest.fixture(scope="module")
def smoke() -> Smoke:
    """Return validated settings, or skip the module."""
    cfg = _settings()
    if cfg is None:
        pytest.skip("set PDP_DDL_SMOKE_DSN to run the live DDL smoke test")
    return cfg


# The isolation module replaces socket.socket.connect/getaddrinfo. Capture the
# genuine implementations at import time (before any fixture runs).
_REAL_CONNECT = socket.socket.connect
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _offline(request, smoke: Smoke) -> Iterator[None]:
    """Override the folder fixture: isolation block plus ONE allowed endpoint."""
    request.getfixturevalue("isolated_network_and_db")
    blocked_connect = socket.socket.connect
    blocked_gai = socket.getaddrinfo

    def connect(self, address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if (
            isinstance(address, tuple)
            and address[0] in LOOPBACK
            and address[1] == smoke.port
        ):
            return _REAL_CONNECT(self, address, *args, **kwargs)
        return blocked_connect(self, address, *args, **kwargs)

    def getaddrinfo(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        if host in LOOPBACK and int(port or 0) == smoke.port:
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        return blocked_gai(host, port, *args, **kwargs)

    # The fmp_cached session guard refuses every pymysql connection except to its
    # own scratch DB. Swap in the genuine __init__, itself restricted to the one
    # allowed endpoint, for the duration of this test only.
    guarded_init = pymysql.connections.Connection.__init__
    real_init = getattr(guarded_init, "_fmp_guard_original", guarded_init)

    def endpoint_checked_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("host") not in LOOPBACK or kwargs.get("port") != smoke.port:
            raise RuntimeError("DDL smoke may only connect to the throwaway server")
        return real_init(self, *args, **kwargs)

    pymysql.connections.Connection.__init__ = endpoint_checked_init  # type: ignore
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        pymysql.connections.Connection.__init__ = guarded_init  # type: ignore
        socket.socket.connect = blocked_connect  # type: ignore[method-assign]
        socket.getaddrinfo = blocked_gai  # type: ignore[assignment]


# ---- helpers -----------------------------------------------------------------


def _connect(cfg: Smoke, database: str | None = None, user=None, password=None):
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=user or cfg.user,
        password=cfg.password if password is None else password,
        database=database,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )


def _exec(conn, sql: str, args=None):
    cur = conn.cursor()
    cur.execute(sql, args)
    return cur


def _rejected(
    conn, sql: str, args=None, code: int | tuple[int, ...] | None = None
) -> str:
    """Execute ``sql`` expecting a MySQL error; return its message."""
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    with pytest.raises(pymysql.MySQLError) as info:
        _exec(conn, sql, args)
    if code is not None:
        allowed = (code,) if isinstance(code, int) else code
        assert info.value.args[0] in allowed
    return str(info.value.args[-1])


def _uid() -> str:
    return str(uuid.uuid4())


def _apply_env(
    monkeypatch: pytest.MonkeyPatch, cfg: Smoke, mirror_db: str, core_db: str
) -> None:
    """Point every settings family at the throwaway server (before/after fixes)."""
    for prefix in ("DB", "MYSQL"):
        monkeypatch.setenv(f"{prefix}_HOST", cfg.host)
        monkeypatch.setenv(f"{prefix}_PORT", str(cfg.port))
        monkeypatch.setenv(f"{prefix}_USER", cfg.user)
        monkeypatch.setenv(f"{prefix}_PASSWORD", cfg.password)
    monkeypatch.setenv("DB_NAME", core_db)
    for prefix, name in (("PDP_MIRROR_DB", mirror_db), ("PDP_PORTFOLIO_DB", core_db)):
        monkeypatch.setenv(f"{prefix}_HOST", cfg.host)
        monkeypatch.setenv(f"{prefix}_PORT", str(cfg.port))
        monkeypatch.setenv(f"{prefix}_USER", cfg.user)
        monkeypatch.setenv(f"{prefix}_PASSWORD", cfg.password)
        monkeypatch.setenv(f"{prefix}_NAME", name)


@dataclass
class Schemas:
    """The two scratch schemas and a per-schema admin connection factory."""

    cfg: Smoke
    mirror_db: str
    core_db: str
    tag: str = ""
    migrator: tuple[str, str] = ("", "")
    users: list[str] = field(default_factory=list)

    def admin(self, database: str | None = None):
        """Return a new admin connection."""
        return _connect(self.cfg, database)


@pytest.fixture
def schemas(smoke: Smoke) -> Iterator[Schemas]:
    """Create uniquely named scratch schemas per test and drop them afterwards.

    Function scoped on purpose: the socket allowance in ``_offline`` is too.
    """
    tag = uuid.uuid4().hex[:10]
    sch = Schemas(smoke, f"pdp_smoke_m_{tag}", f"pdp_smoke_c_{tag}", tag[:6])
    admin = _connect(smoke)
    try:
        for db in (sch.mirror_db, sch.core_db):
            _exec(admin, f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4")
        yield sch
    finally:
        for db in (sch.mirror_db, sch.core_db):
            _exec(admin, f"DROP DATABASE IF EXISTS `{db}`")
        admin.close()


def _run_mirror(
    schemas: Schemas, user=None, password=None, module: Any = mirror
) -> int:
    """Run a mirror migration CLI against the scratch schema (admin default).

    ``module`` is ``migrate_source_mirror`` or ``migrate_mirror_erasure`` (#1580),
    which resolves its target through the same ``TARGET_DATABASE``.
    """
    target = mirror.TARGET_DATABASE

    def connect(_database: str):
        conn = _connect(schemas.cfg, schemas.mirror_db, user=user, password=password)
        conn.autocommit(False)
        return conn

    # The CLI pins the target name; the connect hook redirects to the scratch
    # schema, so ``SELECT DATABASE()`` is compared with the scratch name below.
    original = mirror.TARGET_DATABASE
    mirror.TARGET_DATABASE = schemas.mirror_db
    try:
        return module.run(
            ["--apply", "--yes", "--database", schemas.mirror_db], connect=connect
        )
    finally:
        mirror.TARGET_DATABASE = original
        assert target == original


PORTFOLIO = (
    migrate_core.MIGRATION,
    migrate_facts.MIGRATION,
    migrate_publication.MIGRATION,
    migrate_erasure.MIGRATION,
    migrate_erasure_hardening.MIGRATION,
    # #1643: every publisher, rollback and erasure writes the in-force intervals
    migrate_pointer_rollback.MIGRATION,
    migrate_generation_intervals.MIGRATION,
    # #1673: erasure re-points kept revision links (eraser column grants)
    migrate_erasure_repoint.MIGRATION,
    # #1683: the activity publisher and the eraser write revision lifecycles
    migrate_activity_lifecycle.MIGRATION,
    # #1703/#1704: lifecycle rows go only with their revisions
    migrate_erasure_lifecycle_guard.MIGRATION,
    # #1751: the erasure-era marker on the tombstone (reader column grant)
    migrate_erasure_era.MIGRATION,
    # #1607: header corrections supersede (publisher lineage lookup reads it)
    migrate_activity_supersession.MIGRATION,
)


def _scoped(text: str, tag: str, old_db: str, new_db: str) -> list[str]:
    """Rename schema and roles so the GRANT text runs on the scratch server."""
    text = text.replace(old_db, new_db).replace("'pdp_", f"'{tag}_pdp_")
    body = " ".join(
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("--")
    )
    return [st.strip() + ";" for st in body.split(";") if st.strip()]


def _phase(schemas: Schemas, phase: str) -> list[str]:
    """Phase ``roles`` or ``tables`` grant text of core, facts and publication."""
    out: list[str] = []
    for migration in PORTFOLIO:
        lines: list[str] = []
        assert (
            _migrate.run_migration(
                migration, [f"--emit-grants={phase}"], out=lines.append
            )
            == 0
        )
        out += _scoped("\n".join(lines), schemas.tag, migrate_core.DB, schemas.core_db)
    return out


def _user_for(conn, cfg: Smoke, tag: str, role: str) -> tuple[str, str]:
    name = f"{tag}_u_{role}"[:30]
    password = uuid.uuid4().hex
    _exec(conn, f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'")
    _exec(conn, f"GRANT '{tag}_pdp_{role}' TO '{name}'@'%'")
    _exec(conn, f"SET DEFAULT ROLE ALL TO '{name}'@'%'")
    return name, password


def _run_portfolio(schemas: Schemas, migration: _migrate.Migration) -> int:
    """Run one canonical migration CLI as the pdp_migrator user (scratch schema)."""
    scratch = dataclasses.replace(migration, database=schemas.core_db)
    user, password = schemas.migrator

    def connect(_database: str):
        conn = _connect(schemas.cfg, schemas.core_db, user=user, password=password)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    code = _migrate.run_migration(
        scratch, ["--apply", "--yes"], connect=connect, out=lines.append
    )
    assert _migrate.PORTFOLIO_DATABASE == "openbb_portfolio"
    return code


def _apply_all(schemas: Schemas) -> None:
    assert _run_mirror(schemas) == 0
    assert _run_mirror(schemas, module=mirror_erasure) == 0
    for migration in PORTFOLIO:
        assert _run_portfolio(schemas, migration) == 0


# ---- migrations --------------------------------------------------------------


@pytest.fixture
def applied(schemas: Schemas, monkeypatch: pytest.MonkeyPatch) -> Iterator[Schemas]:
    """Phase-1 grants, apply everything twice as pdp_migrator, phase-2 grants."""
    _apply_env(monkeypatch, schemas.cfg, schemas.mirror_db, schemas.core_db)
    admin = schemas.admin()
    roles: list[str] = []
    try:
        _exec(admin, "SET GLOBAL log_bin_trust_function_creators = 1")
        phase1 = _phase(schemas, "roles")
        roles = [
            r.strip()
            for st in phase1
            if st.startswith("CREATE ROLE")
            for r in st.split("EXISTS", 1)[1].rstrip(";").split(",")
        ]
        for stmt in phase1:
            _exec(admin, stmt)
        schemas.migrator = _user_for(admin, schemas.cfg, schemas.tag, "migrator")
        schemas.users.append(schemas.migrator[0])
        for _ in range(2):  # the second run is a no-op
            _apply_all(schemas)
        for stmt in _phase(schemas, "tables"):
            _exec(admin, stmt)
        yield schemas
    finally:
        for user in schemas.users:
            _exec(admin, f"DROP USER IF EXISTS '{user}'@'%'")
        for role in dict.fromkeys(roles):
            _exec(admin, f"DROP ROLE IF EXISTS {role}")
        admin.close()


def _count(conn, sql: str, args=None) -> int:
    return int(_exec(conn, sql, args).fetchone()[0])


def test_objects_created_and_reapply_is_noop(applied: Schemas) -> None:
    conn = applied.admin()
    tables = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
        (applied.mirror_db,),
    )
    assert tables == len(mirror.TABLES) + 2  # + schema_migrations, source_erasures
    triggers = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema=%s",
        (applied.mirror_db,),
    )
    assert triggers == (
        sum(1 for s in mirror.statements() if s.kind == "trigger")
        + len(mirror_erasure.erasure_table_triggers())
        + len(mirror_erasure.insert_guards())
    )  # the erasure delete triggers replace the originals (same names)
    core = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
        (applied.core_db,),
    )
    assert core == (
        len(migrate_core.TABLE_NAMES)
        + len(migrate_facts.TABLE_NAMES)
        + len(migrate_publication.NEW_TABLE_NAMES)
        + len(migrate_erasure.TABLES)
        + len(migrate_erasure_hardening.TABLES)
        + 1  # pointer_rollback_decisions
        # canonical_generation_intervals and the two backfill gate tables
        + len(migrate_generation_intervals.TABLE_NAMES)
        + len(migrate_activity_lifecycle.TABLE_NAMES)  # #1683 side + gate tables
        + 1
        + len(migrate_erasure_repoint.TABLES)
        + len(migrate_erasure_lifecycle_guard.TABLES)
        + len(migrate_activity_supersession.TABLES)  # #1607
    )
    core_triggers = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema=%s",
        (applied.core_db,),
    )
    assert core_triggers == (
        len(migrate_core.TRIGGERS)
        + len(migrate_facts.TRIGGERS)
        + len(migrate_publication.TRIGGERS)
        + len(migrate_erasure.TRIGGERS)
        + len(migrate_erasure_hardening.TRIGGERS)
        - len(migrate_erasure_hardening.REPLACED_GUARDS)  # #1637 v2 replace v1
        + len(migrate_pointer_rollback.TABLES)
        - 1  # its two append-only triggers
        + len(migrate_generation_intervals.TABLES)
        - len(migrate_generation_intervals.TABLE_NAMES)  # #1643: triggers only
        + len(migrate_erasure_repoint.TRIGGERS)
        - 2  # #1673: one entry is a DROP, and it drops trg_activity_revisions_bu
        + len(migrate_activity_lifecycle.TABLES)
        - len(migrate_activity_lifecycle.TABLE_NAMES)  # #1683: triggers only
        + len(migrate_erasure_lifecycle_guard.TRIGGERS)
        - len(migrate_erasure_lifecycle_guard.DROPS)  # #1703/#1704: v2 replace v1
        + len(migrate_activity_supersession.TRIGGERS)
        - len(migrate_activity_supersession.DROPS)  # #1607: lifecycle bi v2
    )
    # Every FK is owner-scoped: (owner_id, x) -> parent (owner_id, id), or owners.
    rows = _exec(
        conn,
        "SELECT constraint_name, referenced_table_name,"
        " GROUP_CONCAT(column_name ORDER BY ordinal_position),"
        " GROUP_CONCAT(referenced_column_name ORDER BY ordinal_position)"
        " FROM information_schema.key_column_usage WHERE table_schema=%s"
        " AND referenced_table_name IS NOT NULL"
        " GROUP BY table_name, constraint_name, referenced_table_name",
        (applied.core_db,),
    ).fetchall()
    assert len(rows) > 40
    for name, parent, cols, refs in rows:
        if parent == "owners":
            assert (cols, refs) == ("owner_id", "id"), name
        else:
            assert cols.startswith("owner_id,") and refs == "owner_id,id", name
    # DDL itself is re-runnable: forget the version rows and apply again. The
    # guarded FKs and triggers are skipped, not duplicated.
    _exec(conn, f"DELETE FROM `{applied.mirror_db}`.schema_migrations")
    _exec(conn, f"DELETE FROM `{applied.core_db}`.schema_migrations")
    _apply_all(applied)
    assert (
        _count(
            conn,
            "SELECT COUNT(*) FROM information_schema.triggers"
            " WHERE trigger_schema=%s",
            (applied.core_db,),
        )
        == core_triggers
    )
    conn.close()


# ---- mirror behaviour --------------------------------------------------------


def _seed_mirror(conn, schemas: Schemas) -> dict[str, str]:
    db = schemas.mirror_db
    ids = {"binding": _uid(), "run": _uid(), "batch": _uid(), "policy": _uid()}
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_sync_runs (id, binding_id, consent_policy_id,"
        " policy_epoch, requested_by, scope, state, attempts, counters, queued_at)"
        " VALUES (%s,%s,%s,1,'owner','{}','queued',0,'{}',NOW(6))",
        (ids["run"], ids["binding"], ids["policy"]),
    )
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_snapshot_batches (id, binding_id,"
        " remote_account_id, resource, sync_run_id, retrieved_at,"
        " completion_state, page_count, row_count, schema_version, adapter_version)"
        " VALUES (%s,%s,'acct-1','positions_all',%s,NOW(6),'open',0,0,'v1','a1')",
        (ids["batch"], ids["binding"], ids["run"]),
    )
    return ids


def _position(conn, db: str, batch: str, instrument: str = "ins-1") -> None:
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_position_snapshots (batch_id,"
        " remote_instrument_id, units, units_state, price, price_state,"
        " cost_basis_reported, cost_basis_reported_state, cost_basis_semantics,"
        " currency, absent_fields) VALUES (%s,%s,1.5,'value',2.5,'value',NULL,"
        "'absent','unknown','USD',%s)",
        (batch, instrument, json.dumps([])),
    )


def test_mirror_batch_and_child_guards(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.mirror_db
    ids = _seed_mirror(conn, applied)
    batch = ids["batch"]
    _position(conn, db, batch)
    _position(conn, db, batch, "ins-2")
    # An open batch's children are still mutable.
    _exec(
        conn,
        f"UPDATE `{db}`.source_position_snapshots SET price=3.5 WHERE batch_id=%s"
        " AND remote_instrument_id='ins-2'",
        (batch,),
    )
    # Invalid commits are rejected.
    _rejected(
        conn,
        f"UPDATE `{db}`.source_snapshot_batches SET committed_at=NOW(6)" " WHERE id=%s",
        (batch,),
    )
    _exec(
        conn,
        f"UPDATE `{db}`.source_snapshot_batches SET completion_state='complete',"
        " row_count=2, page_count=1, content_sha256=REPEAT('a',64),"
        " committed_at=NOW(6) WHERE id=%s",
        (batch,),
    )
    # Committed: children frozen for INSERT / UPDATE / DELETE.
    _rejected(
        conn,
        f"DELETE FROM `{db}`.source_position_snapshots WHERE batch_id=%s",
        (batch,),
    )
    _rejected(
        conn,
        f"UPDATE `{db}`.source_position_snapshots SET price=9 WHERE batch_id=%s",
        (batch,),
    )
    with pytest.raises(Exception, match="frozen"):
        _position(conn, db, batch, "ins-3")
    # Committed batch mutation / deletion rejected.
    _rejected(
        conn,
        f"UPDATE `{db}`.source_snapshot_batches SET page_count=9 WHERE id=%s",
        (batch,),
    )
    _rejected(conn, f"DELETE FROM `{db}`.source_snapshot_batches WHERE id=%s", (batch,))
    # A child cannot be moved INTO a committed batch from an open one.
    open_batch = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_snapshot_batches (id, binding_id,"
        " remote_account_id, resource, sync_run_id, retrieved_at,"
        " completion_state, page_count, row_count, schema_version, adapter_version)"
        " VALUES (%s,%s,'acct-1','positions_all',%s,NOW(6),'open',0,0,'v1','a1')",
        (open_batch, ids["binding"], ids["run"]),
    )
    _position(conn, db, open_batch)
    _rejected(
        conn,
        f"UPDATE `{db}`.source_position_snapshots SET batch_id=%s WHERE batch_id=%s",
        (batch, open_batch),
    )
    conn.close()


def test_mirror_delete_blocked_on_every_table(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.mirror_db
    ids = _seed_mirror(conn, applied)
    # source_sync_runs row (a "free-moving state" table) cannot be deleted.
    msg = _rejected(
        conn, f"DELETE FROM `{db}`.source_sync_runs WHERE id=%s", (ids["run"],)
    )
    assert "append-only" in msg
    # Every non-batch, non-child table has a BEFORE DELETE trigger.
    rows = _exec(
        conn,
        "SELECT event_object_table FROM information_schema.triggers WHERE"
        " trigger_schema=%s AND event_manipulation='DELETE'",
        (db,),
    ).fetchall()
    guarded = {r[0] for r in rows}
    assert guarded >= {t.name for t in mirror.TABLES}
    conn.close()


def test_mirror_payload_only_changes_by_erasure(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.mirror_db
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_payloads (content_hmac, key_id, ciphertext,"
        " media_type, schema_version, operation, request_params, byte_length)"
        " VALUES (REPEAT('b',64),'k1',x'00','application/json','v1','op','{}',1)",
    )
    _rejected(conn, f"UPDATE `{db}`.source_payloads SET media_type='x'")
    _rejected(conn, f"UPDATE `{db}`.source_payloads SET ciphertext=x'01'")
    _exec(
        conn,
        f"UPDATE `{db}`.source_payloads SET ciphertext=x'', erased_at=NOW(6)",
    )
    _rejected(conn, f"DELETE FROM `{db}`.source_payloads")
    conn.close()


# ---- canonical behaviour -----------------------------------------------------


def _owner(conn, db: str, label: str) -> str:
    oid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.owners (id, owner_id, label) VALUES (%s,%s,%s)",
        (oid, oid, label),
    )
    return oid


def _household(conn, db: str, owner: str, slug: str) -> str:
    hid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.households (id, owner_id, slug) VALUES (%s,%s,%s)",
        (hid, owner, slug),
    )
    return hid


def _account(conn, db: str, owner: str, household: str, label: str) -> str:
    aid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.accounts (id, owner_id, household_id, account_kind,"
        " institution, masked_label, base_currency) VALUES"
        " (%s,%s,%s,'investment','inst',%s,'USD')",
        (aid, owner, household, label),
    )
    return aid


def _link(conn, db: str, owner: str, account: str, key: str, marker, state=None):
    cols = (
        "id, owner_id, account_id, source_kind, source_key, effective_from,"
        " active_marker"
    )
    vals = "%s,%s,%s,'manual',%s,NOW(6),%s"
    args = [_uid(), owner, account, key, marker]
    if state:
        cols += ", link_state"
        vals += ",%s"
        args.append(state)
    _exec(
        conn, f"INSERT INTO `{db}`.account_source_links ({cols}) VALUES ({vals})", args
    )


def test_core_defaults_unique_marker_and_owner_scoping(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.core_db
    own_a = _owner(conn, db, "owner-a")
    own_b = _owner(conn, db, "owner-b")
    # owner scope CHECK: owner_id must equal id.
    _rejected(
        conn,
        f"INSERT INTO `{db}`.owners (id, owner_id, label) VALUES (%s,%s,'bad')",
        (_uid(), _uid()),
    )
    hh_a = _household(conn, db, own_a, "hh")
    acct_a = _account(conn, db, own_a, hh_a, "a-1")
    # FK to a missing owner/household is rejected.
    _rejected(
        conn,
        f"INSERT INTO `{db}`.households (id, owner_id, slug) VALUES (%s,%s,'x')",
        (_uid(), _uid()),
        code=1452,
    )
    # excluded is the default link state.
    _link(conn, db, own_a, acct_a, "snaptrade:b:1", None)
    state = _exec(
        conn, f"SELECT link_state FROM `{db}`.account_source_links"
    ).fetchone()[0]
    assert state == "excluded"
    # Unique active marker: one active per source_key, any number of inactive.
    _link(conn, db, own_a, acct_a, "snaptrade:b:1", 1, "included")
    _rejected(
        conn,
        f"INSERT INTO `{db}`.account_source_links (id, owner_id, account_id,"
        " source_kind, source_key, effective_from, active_marker, link_state)"
        " VALUES (%s,%s,%s,'manual','snaptrade:b:1',NOW(6),1,'included')",
        (_uid(), own_a, acct_a),
        code=1062,
    )
    _link(conn, db, own_a, acct_a, "snaptrade:b:1", None, "superseded")
    _link(conn, db, own_a, acct_a, "snaptrade:b:2", 1, "included")
    # FK: a link to a missing account / owner is rejected.
    _rejected(
        conn,
        f"INSERT INTO `{db}`.account_source_links (id, owner_id, account_id,"
        " source_kind, source_key, effective_from) VALUES (%s,%s,%s,'manual','k',"
        "NOW(6))",
        (_uid(), own_a, _uid()),
        code=1452,
    )
    # Per-owner unique labels: owner B may reuse owner A's account label.
    hh_b = _household(conn, db, own_b, "hh")
    _account(conn, db, own_b, hh_b, "a-1")
    _rejected(
        conn,
        f"INSERT INTO `{db}`.accounts (id, owner_id, household_id, account_kind,"
        " institution, masked_label, base_currency) VALUES"
        " (%s,%s,%s,'investment','inst','a-1','USD')",
        (_uid(), own_a, hh_a),
        code=1062,
    )


def test_core_cross_owner_link_is_rejected(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.core_db
    own_a = _owner(conn, db, "x-owner-a")
    own_b = _owner(conn, db, "x-owner-b")
    hh_a = _household(conn, db, own_a, "xhh")
    acct_a = _account(conn, db, own_a, hh_a, "x-1")
    # Owner B row pointing at owner A's account must not be insertable.
    _rejected(
        conn,
        f"INSERT INTO `{db}`.account_source_links (id, owner_id, account_id,"
        " source_kind, source_key, effective_from) VALUES (%s,%s,%s,'manual',"
        "'x-key',NOW(6))",
        (_uid(), own_b, acct_a),
        code=1452,
    )
    # Owner B account in owner A's household is rejected too.
    _rejected(
        conn,
        f"INSERT INTO `{db}`.accounts (id, owner_id, household_id, account_kind,"
        " institution, masked_label, base_currency) VALUES"
        " (%s,%s,%s,'investment','inst','x-b','USD')",
        (_uid(), own_b, hh_a),
        code=1452,
    )
    # facts: owner B snapshot of owner A's account.
    _rejected(conn, *_snapshot_sql(db, own_b, acct_a, "partial", 0), code=1452)
    # publication: owner B decision naming owner A's approval policy.
    pol_a = _policy(conn, db, own_a, "auto_within_tolerance")
    _rejected(conn, *_decision_sql(db, own_b, "owner", pol_a), code=1452)
    conn.close()


# ---- facts and publication ---------------------------------------------------


def _snapshot_sql(db, owner, account, completeness, rows):
    sid = _uid()
    return (
        f"INSERT INTO `{db}`.account_snapshots (id, owner_id, account_id, resource,"
        " source_kind, valid_as_of, observed_at, completeness, row_count,"
        " candidate_sha256, source_ref) VALUES (%s,%s,%s,'balances','snaptrade',"
        " NOW(6), NOW(6), %s, %s, SHA2(%s, 256), 'batch')",
        (sid, owner, account, completeness, rows, sid),
    )


def _snapshot(conn, db, owner, account, completeness, rows) -> str:
    sql, args = _snapshot_sql(db, owner, account, completeness, rows)
    _exec(conn, sql, args)
    return args[0]


def _balance_sql(db, owner, snap, amount, state, component="cash"):
    return (
        f"INSERT INTO `{db}`.balances (owner_id, snapshot_id, component, currency,"
        " amount, amount_state, sign_convention) VALUES"
        " (%s,%s,%s,'USD',%s,%s,'asset_positive')",
        (owner, snap, component, amount, state),
    )


def _policy(conn, db, owner, mode) -> str:
    pid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.approval_policies (id, owner_id, resource, mode,"
        " effective_from, policy_epoch) VALUES (%s,%s,'positions',%s,NOW(6),1)",
        (pid, owner, mode),
    )
    return pid


def _decision_sql(db, owner, decided_by, policy):
    return (
        f"INSERT INTO `{db}`.reconciliation_decisions (id, owner_id, candidate_ref,"
        " compared_source_kind, discrepancy_class, outcome, decided_by,"
        " approval_policy_id, decided_at, policy_epoch) VALUES"
        " (%s,%s,'cand','snaptrade','none','accepted',%s,%s,NOW(6),1)",
        (_uid(), owner, decided_by, policy),
    )


def _activity(conn, db, owner, account) -> str:
    aid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.activities (id, owner_id, account_id, activity_class,"
        " trade_date) VALUES (%s,%s,%s,'transfer',CURDATE())",
        (aid, owner, account),
    )
    return aid


def _transfer_sql(db, owner, out_id, in_id):
    return (
        f"INSERT INTO `{db}`.transfer_links (id, owner_id, out_activity_id,"
        " in_activity_id, state, evidence) VALUES (%s,%s,%s,%s,%s,'[]')",
        (_uid(), owner, out_id, in_id, "unmatched" if in_id is None else "matched"),
    )


def _base(conn, db: str, tag: str) -> tuple[str, str]:
    own = _owner(conn, db, f"{tag}-owner")
    return own, _account(conn, db, own, _household(conn, db, own, tag), f"{tag}-1")


def test_single_zero_representation(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.core_db
    own, acct = _base(conn, db, "zero")
    snap = _snapshot(conn, db, own, acct, "complete", 3)
    _exec(conn, *_balance_sql(db, own, snap, 0, "value", "a"))  # the one zero
    _exec(conn, *_balance_sql(db, own, snap, None, "absent", "b"))
    _rejected(conn, *_balance_sql(db, own, snap, 0, "zero", "c"), code=1265)
    _rejected(conn, *_balance_sql(db, own, snap, None, "value", "d"), code=3819)
    _rejected(conn, *_balance_sql(db, own, snap, 0, "null", "e"), code=3819)
    conn.close()


def test_snapshot_header_rules_and_empty_header_trigger(applied: Schemas) -> None:
    cfg, conn, db = applied.cfg, applied.admin(), applied.core_db
    own, acct = _base(conn, db, "hdr")
    _rejected(conn, *_snapshot_sql(db, own, acct, "complete", 0), code=3819)
    _rejected(conn, *_snapshot_sql(db, own, acct, "partial", -1), code=3819)
    _rejected(conn, *_snapshot_sql(db, own, acct, "complete_empty", 2), code=3819)
    empty = _snapshot(conn, db, own, acct, "complete_empty", 0)
    full = _snapshot(conn, db, own, acct, "complete", 1)
    # As the publisher: the trigger runs as its definer (pdp_migrator), so this
    # also proves the phase-2 column grants the definer needs.
    name, pw = _user_for(conn, cfg, applied.tag, "publisher")
    applied.users.append(name)
    pub = _connect(cfg, db, user=name, password=pw)
    _exec(pub, *_balance_sql(db, own, full, 5, "value"))
    msg = _rejected(pub, *_balance_sql(db, own, empty, 5, "value"), code=1644)
    assert "complete_empty" in msg
    # Committed evidence: no UPDATE grant, and the trigger refuses even an admin.
    _rejected(pub, f"UPDATE `{db}`.balances SET component='x'", code=1142)
    _rejected(conn, f"UPDATE `{db}`.balances SET component='x'", code=1644)
    _rejected(conn, f"UPDATE `{db}`.account_snapshots SET source_ref='x'", code=1644)
    pub.close()
    conn.close()


def test_transfer_links_dedupe_unmatched_and_refuse_self(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.core_db
    own, acct = _base(conn, db, "xfer")
    out_id, in_id = _activity(conn, db, own, acct), _activity(conn, db, own, acct)
    _exec(conn, *_transfer_sql(db, own, out_id, None))
    _rejected(conn, *_transfer_sql(db, own, out_id, None), code=1062)
    _exec(conn, *_transfer_sql(db, own, out_id, in_id))
    _rejected(conn, *_transfer_sql(db, own, out_id, in_id), code=1062)
    _rejected(conn, *_transfer_sql(db, own, out_id, out_id), code=3819)
    conn.close()


def test_unmapped_link_needs_no_account_but_included_does(applied: Schemas) -> None:
    conn = applied.admin()
    db = applied.core_db
    own, acct = _base(conn, db, "map")
    sql = (
        f"INSERT INTO `{db}`.account_source_links (id, owner_id, account_id,"
        " source_kind, source_key, effective_from, link_state) VALUES"
        " (%s,%s,%s,'snaptrade',%s,NOW(6),%s)"
    )
    _exec(conn, sql, (_uid(), own, None, "snaptrade:b:u1", "excluded"))
    _exec(conn, sql, (_uid(), own, None, "snaptrade:b:u2", "candidate"))
    _rejected(conn, sql, (_uid(), own, None, "snaptrade:b:u3", "included"), code=3819)
    _exec(conn, sql, (_uid(), own, acct, "snaptrade:b:u4", "included"))
    # decision_id is owner-scoped: another owner's decision is refused.
    other, _ = _base(conn, db, "map2")
    mine = _decision_sql(db, own, "owner", None)
    _exec(conn, *mine)
    theirs = _decision_sql(db, other, "owner", None)
    _exec(conn, *theirs)
    with_decision = (
        f"INSERT INTO `{db}`.account_source_links (id, owner_id, source_kind,"
        " source_key, effective_from, decision_id) VALUES"
        " (%s,%s,'snaptrade',%s,NOW(6),%s)"
    )
    _exec(conn, with_decision, (_uid(), own, "snaptrade:b:u5", mine[1][0]))
    _rejected(
        conn, with_decision, (_uid(), own, "snaptrade:b:u6", theirs[1][0]), code=1452
    )
    conn.close()


def test_auto_policy_decision_needs_auto_policy_of_same_owner(
    applied: Schemas,
) -> None:
    conn = applied.admin()
    db = applied.core_db
    own, _acct = _base(conn, db, "auto")
    manual = _policy(conn, db, own, "manual")
    auto = _policy(conn, db, own, "auto_within_tolerance")
    _exec(conn, *_decision_sql(db, own, "owner", None))
    _rejected(conn, *_decision_sql(db, own, "auto_policy", None), code=1644)
    _rejected(conn, *_decision_sql(db, own, "auto_policy", manual), code=1644)
    _exec(conn, *_decision_sql(db, own, "auto_policy", auto))
    # #1606: a held auto row needs no policy; a source cancellation needs the
    # separate auto_source_cancellation mode; other rejections still need one
    cancel = _policy(conn, db, own, "auto_source_cancellation")

    def _auto(outcome, klass, pol):
        sql, args = _decision_sql(db, own, "auto_policy", pol)
        sql = sql.replace("'none','accepted'", "%s,%s")
        return sql, (args[0], args[1], klass, outcome, *args[2:])

    _exec(conn, *_auto("deferred", "approval_required", None))
    _rejected(conn, *_auto("rejected", "not_selected", None), code=1644)
    _rejected(conn, *_auto("rejected", "cancelled_at_source", auto), code=1644)
    _exec(conn, *_auto("rejected", "cancelled_at_source", cancel))
    _rejected(conn, *_auto("accepted", "none", cancel), code=1644)
    _rejected(
        conn,
        f"UPDATE `{db}`.reconciliation_decisions SET approval_policy_id=%s"
        " WHERE decided_by='auto_policy'",
        (manual,),
        code=1644,
    )
    conn.close()


# ---- grants ------------------------------------------------------------------


def test_grant_text_is_valid_and_secret_columns_denied(applied: Schemas) -> None:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    cfg = applied.cfg
    admin = applied.admin()
    tag = applied.tag  # canonical roles exist already (phases run in the fixture)
    statements = _scoped(
        "\n".join(mirror.grant_statements()),
        tag,
        mirror.TARGET_DATABASE,
        applied.mirror_db,
    )
    users = applied.users
    try:
        for stmt in statements:
            _exec(admin, stmt)  # every emitted statement must be valid SQL
        db_c, db_m = applied.core_db, applied.mirror_db
        _exec(
            admin,
            f"INSERT INTO `{db_m}`.source_payloads (content_hmac, key_id,"
            " ciphertext, media_type, schema_version, operation, request_params,"
            " byte_length) VALUES (REPEAT('c',64),'k',x'00','t','v','op','{}',1)",
        )
        oid = _owner(admin, db_c, "grant-owner")
        _exec(
            admin,
            f"INSERT INTO `{db_c}`.connector_bindings (id, owner_id, provider,"
            " secret_ref) VALUES (%s,%s,'snaptrade','vault:ref')",
            (_uid(), oid),
        )
        # core pdp_reader: public binding columns only, never secret_ref.
        name, pw = _user_for(admin, cfg, tag, "reader")
        users.append(name)
        reader = _connect(cfg, db_c, user=name, password=pw)
        _exec(reader, f"SELECT id, provider, state FROM `{db_c}`.connector_bindings")
        _rejected(
            reader, f"SELECT secret_ref FROM `{db_c}`.connector_bindings", code=1143
        )
        _rejected(
            reader, f"SELECT * FROM `{db_c}`.connector_bindings", code=(1142, 1143)
        )
        _rejected(
            reader,
            f"INSERT INTO `{db_c}`.owners (id, owner_id, label)"
            " VALUES ('a','a','b')",
            code=1142,
        )
        reader.close()
        # mirror pdp_mirror_reader: typed tables yes, payload ciphertext no.
        name, pw = _user_for(admin, cfg, tag, "mirror_reader")
        users.append(name)
        mreader = _connect(cfg, db_m, user=name, password=pw)
        _exec(mreader, f"SELECT COUNT(*) FROM `{db_m}`.source_accounts")
        _rejected(
            mreader, f"SELECT ciphertext FROM `{db_m}`.source_payloads", code=1142
        )
        mreader.close()
        # payload reader may read ciphertext; sync writer may not delete.
        name, pw = _user_for(admin, cfg, tag, "payload_reader")
        users.append(name)
        preader = _connect(cfg, db_m, user=name, password=pw)
        _exec(preader, f"SELECT ciphertext FROM `{db_m}`.source_payloads")
        preader.close()
        name, pw = _user_for(admin, cfg, tag, "sync_writer")
        users.append(name)
        writer = _connect(cfg, db_m, user=name, password=pw)
        _rejected(writer, f"DELETE FROM `{db_m}`.source_sync_runs", code=1142)
        writer.close()
    except pymysql.MySQLError as exc:
        pytest.fail(f"grant text rejected by MySQL: {exc.args}")
    finally:
        for user in users:
            _exec(admin, f"DROP USER IF EXISTS '{user}'@'%'")
        for stmt in statements:
            if stmt.startswith("CREATE ROLE"):
                roles = stmt.split("EXISTS", 1)[1].strip().rstrip(";")
                _exec(admin, f"DROP ROLE IF EXISTS {roles}")
        admin.close()


# ---- mirror applied as pdp_migrator (trigger definer) -------------------------


def test_mirror_applied_as_migrator_accepts_writer_and_still_freezes(
    schemas: Schemas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FS-010 applied by a pdp_migrator-only user: its triggers run as that user.

    The writer (and root) can insert a batch and its children and commit it only
    when phase 2 gives the migrator SELECT on the columns the trigger bodies read.
    A post-commit change is still refused by the trigger, not by a grant.
    """
    _apply_env(monkeypatch, schemas.cfg, schemas.mirror_db, schemas.core_db)
    admin = schemas.admin()
    tag, db = schemas.tag, schemas.mirror_db

    def scoped(phase: str) -> list[str]:
        text = "\n".join(mirror.grant_statements(phase))
        return _scoped(text, tag, mirror.TARGET_DATABASE, db)

    phase1 = scoped("roles")
    roles = phase1[0].split("EXISTS", 1)[1].strip().rstrip(";")
    users: list[str] = []
    try:
        _exec(admin, "SET GLOBAL log_bin_trust_function_creators = 1")
        for stmt in phase1:
            _exec(admin, stmt)
        migrator = _user_for(admin, schemas.cfg, tag, "migrator")
        users.append(migrator[0])
        assert _run_mirror(schemas, *migrator) == 0
        definers = {
            r[0]
            for r in _exec(
                admin,
                "SELECT DISTINCT definer FROM information_schema.triggers"
                " WHERE trigger_schema=%s",
                (db,),
            ).fetchall()
        }
        assert definers == {f"{migrator[0]}@%"}
        for stmt in scoped("tables"):
            _exec(admin, stmt)
        # The definer account may be locked after apply; its triggers still run.
        _exec(admin, f"ALTER USER '{migrator[0]}'@'%' ACCOUNT LOCK")
        name, pw = _user_for(admin, schemas.cfg, tag, "sync_writer")
        users.append(name)
        writer = _connect(schemas.cfg, db, user=name, password=pw)
        ids = _seed_mirror(writer, schemas)
        batch = ids["batch"]
        _position(writer, db, batch)
        _exec(
            writer,
            f"INSERT INTO `{db}`.source_balance_snapshots (batch_id, component,"
            " currency, amount, amount_state) VALUES (%s,'cash','USD',1,'value')",
            (batch,),
        )
        _exec(
            writer,
            f"UPDATE `{db}`.source_snapshot_batches SET completion_state='complete',"
            " row_count=2, page_count=1, content_sha256=REPEAT('a',64),"
            " committed_at=NOW(6) WHERE id=%s",
            (batch,),
        )
        # Post-commit: the trigger (definer = migrator) still refuses changes.
        assert "frozen" in _rejected(
            writer,
            f"UPDATE `{db}`.source_snapshot_batches SET page_count=9 WHERE id=%s",
            (batch,),
            code=1644,
        )
        with pytest.raises(Exception, match="frozen"):
            _position(writer, db, batch, "ins-late")
        # root is subject to the same definer privileges: also refused by trigger.
        assert "frozen" in _rejected(
            admin,
            f"UPDATE `{db}`.source_position_snapshots SET batch_id=batch_id"
            " WHERE batch_id=%s",
            (batch,),
            code=1644,
        )
        writer.close()
    finally:
        for user in users:
            _exec(admin, f"DROP USER IF EXISTS '{user}'@'%'")
        _exec(admin, f"DROP ROLE IF EXISTS {roles}")
        admin.close()

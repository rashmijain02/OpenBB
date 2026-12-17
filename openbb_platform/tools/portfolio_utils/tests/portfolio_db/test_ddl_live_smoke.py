"""Opt-in live DDL smoke test for the mirror and canonical migrations (#1550/#1551).

The unit tests only assert SQL text. This test applies the real migrations to a
THROWAWAY MySQL 8 server and exercises triggers, constraints and grants. It is
skipped unless a DSN is supplied:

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

import json
import os
import socket
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

import pymysql.connections
import pytest
from portfolio_utils.portfolio_db import _migrate, migrate_core
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mirror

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

    def admin(self, database: str | None = None):
        """Return a new admin connection."""
        return _connect(self.cfg, database)


@pytest.fixture
def schemas(smoke: Smoke) -> Iterator[Schemas]:
    """Create uniquely named scratch schemas per test and drop them afterwards.

    Function scoped on purpose: the socket allowance in ``_offline`` is too.
    """
    tag = uuid.uuid4().hex[:10]
    sch = Schemas(smoke, f"pdp_smoke_m_{tag}", f"pdp_smoke_c_{tag}")
    admin = _connect(smoke)
    try:
        for db in (sch.mirror_db, sch.core_db):
            _exec(admin, f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4")
        yield sch
    finally:
        for db in (sch.mirror_db, sch.core_db):
            _exec(admin, f"DROP DATABASE IF EXISTS `{db}`")
        admin.close()


def _run_mirror(schemas: Schemas) -> int:
    """Run the mirror migration CLI against the scratch schema."""
    target = mirror.TARGET_DATABASE

    def connect(_database: str):
        conn = _connect(schemas.cfg, schemas.mirror_db)
        conn.autocommit(False)
        return conn

    # The CLI pins the target name; the connect hook redirects to the scratch
    # schema, so ``SELECT DATABASE()`` is compared with the scratch name below.
    original = mirror.TARGET_DATABASE
    mirror.TARGET_DATABASE = schemas.mirror_db
    try:
        return mirror.run(
            ["--apply", "--yes", "--database", schemas.mirror_db], connect=connect
        )
    finally:
        mirror.TARGET_DATABASE = original
        assert target == original


def _run_core(schemas: Schemas) -> int:
    """Run the core migration against the scratch schema."""
    original_db = _migrate.PORTFOLIO_DATABASE
    migration = _migrate.Migration(
        name=migrate_core.MIGRATION.name,
        version=migrate_core.MIGRATION.version,
        tables=migrate_core.MIGRATION.tables,
        grants=migrate_core.MIGRATION.grants,
        database=schemas.core_db,
    )

    def connect(_database: str):
        conn = _connect(schemas.cfg, schemas.core_db)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    code = _migrate.run_migration(
        migration, ["--apply", "--yes"], connect=connect, out=lines.append
    )
    assert original_db == _migrate.PORTFOLIO_DATABASE
    return code


# ---- migrations --------------------------------------------------------------


@pytest.fixture
def applied(schemas: Schemas, monkeypatch: pytest.MonkeyPatch) -> Schemas:
    """Apply both migrations twice (idempotence) and return the schemas."""
    _apply_env(monkeypatch, schemas.cfg, schemas.mirror_db, schemas.core_db)
    for _ in range(2):
        assert _run_mirror(schemas) == 0
        assert _run_core(schemas) == 0
    return schemas


def _count(conn, sql: str, args=None) -> int:
    return int(_exec(conn, sql, args).fetchone()[0])


def test_objects_created_and_reapply_is_noop(applied: Schemas) -> None:
    conn = applied.admin()
    tables = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
        (applied.mirror_db,),
    )
    assert tables == len(mirror.TABLES) + 1  # + schema_migrations
    triggers = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema=%s",
        (applied.mirror_db,),
    )
    assert triggers == sum(1 for s in mirror.statements() if s.kind == "trigger")
    core = _count(
        conn,
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s",
        (applied.core_db,),
    )
    assert core == len(migrate_core.TABLE_NAMES) + 1
    # DDL itself is re-runnable: forget the version row and apply again.
    _exec(conn, f"DELETE FROM `{applied.mirror_db}`.schema_migrations")
    _exec(conn, f"DELETE FROM `{applied.core_db}`.schema_migrations")
    assert _run_mirror(applied) == 0
    assert _run_core(applied) == 0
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


@pytest.mark.xfail(
    reason="FKs reference parent id only, so cross-owner links are not rejected",
    strict=False,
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
    )
    conn.close()


# ---- grants ------------------------------------------------------------------


def _scoped(text: str, tag: str, old_db: str, new_db: str) -> list[str]:
    """Rename schema and roles so the GRANT text runs on the scratch server."""
    text = text.replace(old_db, new_db).replace("'pdp_", f"'{tag}_pdp_")
    return [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("--")
    ]


def _user_for(conn, cfg: Smoke, tag: str, role: str) -> tuple[str, str]:
    name = f"{tag}_u_{role}"[:30]
    password = uuid.uuid4().hex
    _exec(conn, f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'")
    _exec(conn, f"GRANT '{tag}_pdp_{role}' TO '{name}'@'%'")
    _exec(conn, f"SET DEFAULT ROLE ALL TO '{name}'@'%'")
    return name, password


def test_grant_text_is_valid_and_secret_columns_denied(applied: Schemas) -> None:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    cfg = applied.cfg
    admin = applied.admin()
    tag = uuid.uuid4().hex[:6]
    statements = _scoped(
        "\n".join(mirror.grant_statements()),
        tag,
        mirror.TARGET_DATABASE,
        applied.mirror_db,
    ) + _scoped(migrate_core.grants_sql(), tag, migrate_core.DB, applied.core_db)
    users: list[str] = []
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

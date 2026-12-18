"""FS-024 (#1565): shadow sync against a THROWAWAY MySQL with the real FS-010 DDL.

Opt-in like ``test_mirror_repository_live.py``: skipped unless
``PDP_DDL_SMOKE_HOST/PORT/USER/PASSWORD`` point at a loopback, non-3306 server
(e.g. ``docker run --rm -p 127.0.0.1:34017:3306 mysql:8.4``). It creates and
drops ``openbb_snaptrade_cache`` there. SnapTrade is never contacted: the
transport is the synthetic routing fake. Proves on InnoDB: the locking
single-flight claim under real concurrency, a full shadow run with watermark
and no-change receipts, and a kill-switch stop that commits no partial batch.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import os
import secrets
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_core,
    migrate_facts,
    migrate_mapping,
    migrate_publication,
)
from portfolio_utils.portfolio_db.mapping import (
    CanonicalAccount,
    MappingDecision,
    MappingEngine,
    ReviewItem,
    SourceLink,
)
from portfolio_utils.portfolio_db.mapping_mysql import MySqlMappingRepository
from portfolio_utils.snaptrade import sync as sync_mod
from portfolio_utils.snaptrade.sync import MappingEngineScope, ShadowSync, SyncConfig
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm
from portfolio_utils.snaptrade_cache.repository import (
    MirrorError,
    MirrorRepository,
    StoragePolicy,
)

from ..snaptrade.test_shadow_sync import A101, NOW, OWNER, Keys, World

pymysql = pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration

DB = mm.TARGET_DATABASE
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _settings() -> dict:
    host = os.environ.get("PDP_DDL_SMOKE_HOST")
    port = os.environ.get("PDP_DDL_SMOKE_PORT")
    user = os.environ.get("PDP_DDL_SMOKE_USER")
    password = os.environ.get("PDP_DDL_SMOKE_PASSWORD")
    if not (host and port and user and password is not None):
        pytest.skip("PDP_DDL_SMOKE_* not set (opt-in throwaway MySQL)")
    if host not in LOOPBACK:
        pytest.fail("refusing: PDP_DDL_SMOKE_HOST must be loopback")
    if int(port) == 3306:
        pytest.fail("refusing: PDP_DDL_SMOKE_PORT must not be 3306")
    return {"host": host, "port": int(port), "user": user, "password": password}


@pytest.fixture(scope="module")
def _pymysql_guard_lifted():
    """Lift the suite-wide pymysql guard for this module only (loopback only)."""
    cls = pymysql.connections.Connection
    guarded = cls.__init__
    original = getattr(guarded, "_fmp_guard_original", guarded)
    cls.__init__ = original  # type: ignore[method-assign]
    try:
        yield
    finally:
        cls.__init__ = guarded  # type: ignore[method-assign]


SYNC_USER = "fs024_sync_writer"


@pytest.fixture(scope="module")
def connect(_pymysql_guard_lifted):
    """Admin connections (setup and assertions only) plus the writer user.

    The sync itself runs as ``SYNC_USER``, which holds ONLY the
    ``pdp_sync_writer`` role exactly as ``grant_statements()`` emits it.
    """
    cfg = _settings()
    admin = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True)
    cur = admin.cursor()
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    cur.execute(f"CREATE DATABASE {DB} CHARACTER SET utf8mb4")
    cur.execute(f"USE {DB}")
    for stmt in mm.statements():
        cur.execute(stmt.sql)
    for stmt in mm.grant_statements("all"):
        cur.execute(stmt)
    password = secrets.token_hex(16)
    cur.execute(f"DROP USER IF EXISTS '{SYNC_USER}'@'%'")
    cur.execute(f"CREATE USER '{SYNC_USER}'@'%%' IDENTIFIED BY %s", (password,))
    cur.execute(f"GRANT 'pdp_sync_writer' TO '{SYNC_USER}'@'%'")
    cur.execute(f"SET DEFAULT ROLE 'pdp_sync_writer' TO '{SYNC_USER}'@'%'")
    writer_cfg = {**cfg, "user": SYNC_USER, "password": password}

    def _admin():
        return pymysql.connect(**cfg, database=DB, charset="utf8mb4", autocommit=False)

    def _writer():
        return pymysql.connect(
            **writer_cfg, database=DB, charset="utf8mb4", autocommit=False
        )

    _admin.writer = _writer  # type: ignore[attr-defined]
    yield _admin
    cur.execute(f"DROP USER IF EXISTS '{SYNC_USER}'@'%'")
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    admin.close()


def test_writer_user_holds_only_the_sync_writer_role(connect):
    rows = _query(connect, f"SHOW GRANTS FOR '{SYNC_USER}'@'%'")
    text = " ".join(r[0] for r in rows)
    assert "`pdp_sync_writer`" in text
    for other in ("pdp_publisher", "pdp_migrator", "pdp_owner_control"):
        assert other not in text
    assert "ALL PRIVILEGES" not in text


def _query(connect, sql, params=None):
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


@pytest.fixture
def world(tmp_path: Path, connect) -> World:
    w = World(tmp_path)
    w.mirror = MirrorRepository(connect.writer, Keys(), StoragePolicy(10**12))
    w.sync = ShadowSync(
        w.reader,
        w.mirror,
        w.control,
        MappingEngineScope(MappingEngine(w.mapping)),
        config=SyncConfig(page_size=4),
        clock=lambda: NOW,
        locks=sync_mod._BindingLocks(),
    )
    return w


@pytest.fixture
def isolation(connect, request):
    """Set the SERVER default isolation for new sessions; restore afterwards."""
    level = request.param
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT @@GLOBAL.transaction_isolation")
        before = cur.fetchone()[0]
        cur.execute(f"SET GLOBAL transaction_isolation = '{level}'")
        yield level
        cur.execute(f"SET GLOBAL transaction_isolation = '{before}'")
    finally:
        conn.close()


@pytest.mark.parametrize(
    "isolation", ["REPEATABLE-READ", "READ-COMMITTED"], indirect=True
)
def test_concurrent_claims_admit_exactly_one_run(connect, isolation):
    probe = connect.writer()
    try:
        cur = probe.cursor()
        cur.execute("SELECT @@SESSION.transaction_isolation")
        assert cur.fetchone()[0] == isolation
    finally:
        probe.close()
    repo = MirrorRepository(connect.writer, Keys(), StoragePolicy(10**12))
    binding = f"44444444-4444-4444-8444-4444444444{len(isolation):02d}"
    barrier = threading.Barrier(8)
    won: list[str] = []
    lost: list[str] = []

    def claim():
        barrier.wait()
        try:
            won.append(
                repo.claim_sync_run(
                    binding_id=binding,
                    consent_policy_id="c",
                    policy_epoch=1,
                    requested_by="schedule",
                    scope={},
                )
            )
        except MirrorError as exc:  # live run seen, or a lost lock race
            lost.append(exc.error_class or "")

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1 and len(lost) == 7
    assert set(lost) == {"in_flight"}  # a lost deadlock is in_flight, not failed
    rows = _query(
        connect,
        "SELECT state FROM source_sync_runs WHERE binding_id = %s",
        (binding,),
    )
    assert rows == (("fetching",),)


def test_full_shadow_run_then_no_change_on_real_ddl(world, connect):
    report = world.sync.run(world.job())
    assert report.outcome == "complete"
    ((state,),) = _query(
        connect, "SELECT state FROM source_sync_runs WHERE id = %s", (report.run_id,)
    )
    assert state == "complete"
    ((through,),) = _query(
        connect,
        "SELECT complete_through FROM source_fetch_coverage WHERE sync_run_id = %s "
        "AND resource = 'transactions' AND remote_account_id = %s",
        (report.run_id, A101),
    )
    assert through == NOW.date() - timedelta(days=1)
    ((batches,),) = _query(connect, "SELECT COUNT(*) FROM source_snapshot_batches")
    again = world.sync.run(world.job(("positions",)))
    assert again.outcome == "complete" and again.counters["no_change"] == 2
    ((after,),) = _query(connect, "SELECT COUNT(*) FROM source_snapshot_batches")
    assert after == batches


def test_pause_while_positions_in_flight_commits_nothing_on_real_ddl(world, connect):
    world.transport.hooks["/positions/all"] = lambda _q: world.control.pause(
        OWNER, "snaptrade"
    )
    report = world.sync.run(world.job())
    assert report.outcome == "paused"
    rows = _query(
        connect,
        "SELECT COUNT(*) FROM source_snapshot_batches WHERE sync_run_id = %s",
        (report.run_id,),
    )
    assert rows == ((0,),)


def test_kill_switch_between_pages_on_real_ddl(world, connect):
    def pause(query):
        if query.get("offset") == "0":
            world.control.pause(OWNER, "snaptrade")

    world.transport.hooks["/transactions"] = pause
    report = world.sync.run(world.job())
    assert report.outcome == "paused"
    rows = _query(
        connect,
        "SELECT COUNT(*) FROM source_fetch_coverage WHERE sync_run_id = %s "
        "AND resource = 'transactions'",
        (report.run_id,),
    )
    assert rows == ((0,),)
    open_batches = _query(
        connect,
        "SELECT COUNT(*) FROM source_snapshot_batches WHERE sync_run_id = %s "
        "AND (committed_at IS NULL OR completion_state <> 'complete')",
        (report.run_id,),
    )
    assert open_batches == ((0,),)


def test_writer_role_is_least_privilege_but_can_claim(connect):
    conn = connect.writer()
    try:
        cur = conn.cursor()
        cur.execute("SELECT CURRENT_ROLE()")
        assert "pdp_sync_writer" in cur.fetchone()[0]
        # The claim's locking read works with the emitted column-level UPDATE.
        cur.execute(
            "SELECT id FROM source_sync_runs WHERE binding_id = %s "
            "AND state IN ('fetching', 'validating') FOR UPDATE",
            ("55555555-5555-4555-8555-555555555555",),
        )
        conn.rollback()
        # Columns outside the grant stay read-only for the writer.
        with pytest.raises(pymysql.err.OperationalError) as err:
            cur.execute("UPDATE source_sync_runs SET binding_id = 'x' WHERE 1 = 0")
        assert err.value.args[0] in (1142, 1143)
        with pytest.raises(pymysql.err.OperationalError):
            cur.execute("DELETE FROM source_sync_runs WHERE 1 = 0")
    finally:
        conn.close()


# -- local state in the real ``openbb_portfolio`` schema (AT-31, #1650) ------------

PORTFOLIO_MIGRATIONS = (
    migrate_core.MIGRATION,
    migrate_facts.MIGRATION,
    migrate_publication.MIGRATION,
    migrate_mapping.MIGRATION,
)
LOCAL_TABLES = (
    "accounts",
    "account_mapping_profiles",
    "account_annotations",
    "account_classifications",
    "portfolios",
    "portfolio_account_assignments",
    "portfolio_groupings",
    "account_source_links",
    "account_mapping_decisions",
    "account_review_items",
)
PDB = migrate_core.DB


def _grant_statements(text: str) -> list[str]:
    body = "\n".join(
        ln for ln in text.splitlines() if ln.strip() and not ln.startswith("--")
    )
    return [st.strip() for st in body.split(";") if st.strip()]


@pytest.fixture(scope="module")
def portfolio_db(connect):
    """Apply the real core/facts/publication/mapping DDL and grants to ``openbb_portfolio``.

    Applied as the throwaway server's root account. ``pdp_sync_writer`` already
    exists (the mirror fixture) and receives exactly the emitted core grants.
    """
    cfg = _settings()
    root = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True)
    cur = root.cursor()
    cur.execute("SET GLOBAL log_bin_trust_function_creators = 1")
    cur.execute(f"DROP DATABASE IF EXISTS {PDB}")
    cur.execute(f"CREATE DATABASE {PDB} CHARACTER SET utf8mb4")

    def open_core(_database: str = PDB):
        return pymysql.connect(**cfg, database=PDB, charset="utf8mb4", autocommit=False)

    for migration in PORTFOLIO_MIGRATIONS:
        if migration.grants:
            for stmt in _grant_statements(migration.grants()):
                cur.execute(stmt)
    for migration in PORTFOLIO_MIGRATIONS:
        code = _migrate.run_migration(
            migration, ["--apply", "--yes"], connect=open_core, out=lambda _s: None
        )
        assert code == 0, migration.name
    for migration in PORTFOLIO_MIGRATIONS:
        if migration.table_grants:
            for stmt in _grant_statements(migration.table_grants()):
                cur.execute(stmt)
    open_core.root = lambda: pymysql.connect(  # type: ignore[attr-defined]
        **cfg, database=PDB, charset="utf8mb4", autocommit=True
    )
    yield open_core
    cur.execute(f"DROP DATABASE IF EXISTS {PDB}")
    root.close()


def test_writer_cannot_write_local_label_note_or_grouping_tables(portfolio_db, connect):
    conn = connect.writer()
    try:
        cur = conn.cursor()
        statements = [
            f"UPDATE {PDB}.accounts SET masked_label = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_annotations (id) VALUES ('x')",  # noqa: S608
            f"UPDATE {PDB}.portfolios SET label = 'x' WHERE 1 = 0",  # noqa: S608
            f"UPDATE {PDB}.portfolio_groupings SET item_key = 'x' WHERE 1 = 0",  # noqa: S608
            f"UPDATE {PDB}.portfolio_account_assignments SET role = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_classifications (id) VALUES ('x')",  # noqa: S608
            f"UPDATE {PDB}.account_classifications SET tax_type = 'x' WHERE 1 = 0",  # noqa: S608
            f"UPDATE {PDB}.account_source_links SET link_state = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_source_links (id) VALUES ('x')",  # noqa: S608
            f"UPDATE {PDB}.account_mapping_decisions SET action = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_mapping_decisions (id) VALUES ('x')",  # noqa: S608
            f"UPDATE {PDB}.account_review_items SET status = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_review_items (id) VALUES ('x')",  # noqa: S608
            f"UPDATE {PDB}.account_mapping_profiles SET account_type = 'x' WHERE 1 = 0",  # noqa: S608
            f"INSERT INTO {PDB}.account_mapping_profiles (account_id) VALUES ('x')",  # noqa: S608
            f"INSERT INTO {PDB}.accounts (id) VALUES ('x')",  # noqa: S608
        ]
        statements += [
            f"DELETE FROM {PDB}.{t} WHERE 1 = 0" for t in LOCAL_TABLES  # noqa: S608
        ]
        for sql in statements:
            with pytest.raises(pymysql.err.OperationalError) as err:
                cur.execute(sql)
            assert err.value.args[0] in (1142, 1143), sql
    finally:
        conn.close()


def _seed_local_state(portfolio_db) -> tuple[str, str]:
    """Seed one owner's local state under fresh ids (safe to call per test)."""
    tag = secrets.token_hex(4)
    owner = f"{tag}-0000-4000-8000-000000000001"
    household = f"{tag}-0000-4000-8000-000000000002"
    binding = f"{tag}-0000-4000-8000-000000000003"
    acct1, acct2 = f"{tag}-acct-1", f"{tag}-acct-2"
    root = portfolio_db.root()
    cur = root.cursor()
    cur.execute(
        f"INSERT INTO {PDB}.owners (id, owner_id, label) VALUES (%s, %s, %s)",  # noqa: S608
        (owner, owner, f"resync-{tag}"),
    )
    cur.execute(
        f"INSERT INTO {PDB}.households (id, owner_id, slug) VALUES (%s, %s, 'h1')",  # noqa: S608
        (household, owner),
    )
    cur.execute(
        f"INSERT INTO {PDB}.connector_bindings (id, owner_id, provider, secret_ref) "  # noqa: S608
        "VALUES (%s, %s, 'snaptrade', %s)",
        (binding, owner, f"ref-{tag}"),
    )
    repo = MySqlMappingRepository(connect=portfolio_db)
    for acct, label in ((acct1, "Retirement ****0101"), (acct2, "Brokerage ****0102")):
        repo.add_account(
            CanonicalAccount(
                acct, owner, household, "investment", "Fidelity",
                label, "USD", account_type="IRA",
            )
        )  # fmt: skip
    # Mapping state: an owner decision, the link it produced, and a review item.
    source_key = f"snaptrade:{binding}:remote-{tag}"
    at = datetime(2026, 1, 1)
    repo.add_review_item(
        ReviewItem(f"{tag}-review-1", owner, source_key, "mapping_required", (), at)
    )
    repo.append_decision(
        MappingDecision(
            f"{tag}-decision-1", owner, source_key, "map_existing", "owner", at,
            acct1, f"{tag}-review-1", (),
        )
    )  # fmt: skip
    repo.add_link(
        SourceLink(
            f"{tag}-link-1", owner, acct1, source_key, binding, f"remote-{tag}",
            "included", f"{tag}-decision-1", at,
        )
    )  # fmt: skip
    cur.execute(
        f"INSERT INTO {PDB}.account_annotations (id, owner_id, account_id, "  # noqa: S608
        f"note_kind, body) VALUES ('{tag}-n-1', %s, %s, 'note', 'rollover')",
        (owner, acct1),
    )
    cur.execute(
        f"INSERT INTO {PDB}.account_classifications (id, owner_id, account_id, "  # noqa: S608
        f"tax_type, is_liability, in_net_worth, source, effective_from) VALUES "
        f"('{tag}-c-1', %s, %s, 'ira', 0, 1, 'owner', '2026-01-01 00:00:00')",
        (owner, acct1),
    )
    cur.execute(
        f"INSERT INTO {PDB}.portfolios (id, owner_id, household_id, label, purpose, "  # noqa: S608
        f"reporting_currency, grouping_policy) VALUES ('{tag}-p-1', %s, %s, 'Core', "
        "'growth', 'USD', '{\"by\": \"sleeve\"}')",
        (owner, household),
    )
    cur.execute(
        f"INSERT INTO {PDB}.portfolio_account_assignments (id, owner_id, "  # noqa: S608
        f"portfolio_id, account_id, role, effective_from) VALUES "
        f"('{tag}-a-1', %s, '{tag}-p-1', %s, 'member', '2026-01-01')",
        (owner, acct1),
    )
    cur.execute(
        f"INSERT INTO {PDB}.portfolio_groupings (id, owner_id, portfolio_id, kind, "  # noqa: S608
        f"item_key, payload, effective_from) VALUES ('{tag}-g-1', %s, '{tag}-p-1', "
        "'sleeve', 'growth', '{\"weight\": 0.6}', '2026-01-01')",
        (owner,),
    )
    # The owner's own edits: a relabel and a regrouping.
    cur.execute(
        f"UPDATE {PDB}.accounts SET masked_label = 'Roth (mine) ****0101' "  # noqa: S608
        "WHERE id = %s",
        (acct1,),
    )
    cur.execute(
        f'UPDATE {PDB}.portfolios SET grouping_policy = \'{{"by": "region"}}\' '  # noqa: S608
        "WHERE id = %s",
        (f"{tag}-p-1",),
    )
    root.close()
    return owner, household


def _dump_local(portfolio_db) -> dict[str, tuple]:
    root = portfolio_db.root()
    try:
        cur = root.cursor()
        out = {}
        for table in LOCAL_TABLES:
            cur.execute(f"SELECT * FROM {PDB}.{table} ORDER BY 1")  # noqa: S608
            out[table] = tuple(cur.fetchall())
        return out
    finally:
        root.close()


def test_shadow_resync_leaves_local_labels_groupings_and_mappings_unchanged(
    world, portfolio_db
):
    _seed_local_state(portfolio_db)
    _seed_local_state(portfolio_db)  # fresh ids per call: re-seeding must not 1062
    before = _dump_local(portfolio_db)
    assert all(before[t] for t in LOCAL_TABLES), "a seeded table is empty"
    assert any("Roth (mine)" in str(r) for r in before["accounts"])
    assert world.sync.run(world.job()).outcome == "complete"
    world.transport.positions = "positions/positions_empty_complete.json"
    assert world.sync.run(world.job()).outcome == "complete"
    assert _dump_local(portfolio_db) == before

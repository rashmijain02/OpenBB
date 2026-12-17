"""Opt-in live test: restricted mirror API on a THROWAWAY MySQL 8 (#1561).

Reuses the DDL smoke harness: the real mirror and canonical migrations are
applied, the real mirror grant text is run, and the API reads as a user that
holds only the ``pdp_mirror_reader`` role. Skipped unless ``PDP_DDL_SMOKE_DSN``
names a loopback, non-3306 server, e.g.::

    docker run -d --rm --name pdp-mirror-api -p 127.0.0.1:34015:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34015' pytest -m integration \
        tests/portfolio_db/test_mirror_read_api_live.py

All rows are synthetic; schemas, users and roles are dropped afterwards.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: D103, F401, F811, S608

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mirror
from portfolio_utils.snaptrade_cache.read_api.repository import MirrorReadRepository
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorReadService,
    MirrorScope,
    account_ref,
)

from .test_ddl_live_smoke import (  # fixtures are re-exported on purpose
    Schemas,
    _connect,
    _exec,
    _offline,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

REMOTE = "remote-acct-live-0001"
KEY = b"synthetic-live-ref-key-0123456789abcdef"


@dataclass
class World:
    """Seeded mirror plus a service connected as pdp_mirror_reader."""

    schemas: Schemas
    svc: MirrorReadService
    scope: MirrorScope
    other: MirrorScope
    run_ok: str
    batch: str
    other_batch: str
    reader: tuple[str, str]


def _run(conn, db, binding, state, queued, counters='{"pages": 3}') -> str:
    rid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_sync_runs (id, binding_id, consent_policy_id,"
        " policy_epoch, requested_by, scope, state, attempts, counters, error_class,"
        " queued_at, finished_at) VALUES (%s,%s,%s,1,'owner',%s,%s,1,%s,%s,%s,%s)",
        (
            rid,
            binding,
            _uid(),
            json.dumps({"accounts": [REMOTE]}),
            state,
            counters,
            None if state == "complete" else "rate_limited",
            queued,
            queued if state == "complete" else None,
        ),
    )
    return rid


def _batch(conn, db, binding, run, state="complete_empty") -> str:
    bid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_snapshot_batches (id, binding_id,"
        " remote_account_id, resource, sync_run_id, retrieved_at,"
        " completion_state, page_count, row_count, schema_version, adapter_version)"
        " VALUES (%s,%s,%s,'positions_all',%s,'2026-12-17 08:00:00',%s,1,0,'v1','a1')",
        (bid, binding, REMOTE, run, state),
    )
    return bid


def _capability(conn, db, binding, resource, rev, support) -> None:
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_capabilities (binding_id, remote_account_id,"
        " resource, observed_revision, content_sha256, support_state,"
        " supported_fields, evidence_kind, evidence_at)"
        " VALUES (%s,%s,%s,%s,SHA2(%s,256),%s,'[\"units\"]','probe',"
        "'2026-12-17 07:00:00')",
        (binding, REMOTE, resource, rev, f"{resource}{rev}", support),
    )


def _coverage(conn, db, binding, run, batch, resource) -> None:
    _exec(
        conn,
        f"INSERT INTO `{db}`.source_fetch_coverage (binding_id, remote_account_id,"
        " resource, batch_id, state, page_count, initial_sync_state, sync_run_id,"
        " recorded_at) VALUES (%s,%s,%s,%s,'verified_empty',1,'done',%s,"
        "'2026-12-17 08:00:01')",
        (binding, REMOTE, resource, batch, run),
    )


@pytest.fixture
def world(applied: Schemas) -> Iterator[World]:
    admin = applied.admin()
    db, tag = applied.mirror_db, applied.tag
    statements = _scoped(
        "\n".join(mirror.grant_statements()), tag, mirror.TARGET_DATABASE, db
    )
    for stmt in statements:
        _exec(admin, stmt)
    mine, theirs = _uid(), _uid()
    run_old = _run(admin, db, mine, "complete", "2026-12-16 08:00:00")
    # 1 microsecond apart: the keyset cursor must keep microseconds
    _run(admin, db, mine, "failed", "2026-12-17 08:00:00.654321")
    _run(admin, db, mine, "queued", "2026-12-17 08:00:00.654320")
    run_other = _run(admin, db, theirs, "complete", "2026-12-17 09:00:00")
    batch = _batch(admin, db, mine, run_old)
    other_batch = _batch(admin, db, theirs, run_other)
    _exec(
        admin,
        f"UPDATE `{db}`.source_snapshot_batches SET committed_at = NOW(6),"
        " content_sha256 = SHA2(id, 256)"
        " WHERE id IN (%s, %s)",
        (batch, other_batch),
    )
    _capability(admin, db, mine, "positions", 1, "unverified")
    _capability(admin, db, mine, "positions", 2, "verified_supported")
    _capability(admin, db, mine, "orders", 1, "unsupported")
    _capability(admin, db, theirs, "positions", 1, "verified_supported")
    _coverage(admin, db, mine, run_old, batch, "positions_all")
    _coverage(admin, db, mine, run_old, batch, "balances_v2")
    _coverage(admin, db, theirs, run_other, other_batch, "positions_all")
    _exec(
        admin,
        f"INSERT INTO `{db}`.source_payloads (content_hmac, key_id, ciphertext,"
        " media_type, schema_version, operation, request_params, byte_length)"
        " VALUES (REPEAT('d',64),'k',x'00','t','v','op','{}',1)",
    )
    name, pw = _user_for(admin, applied.cfg, tag, "mirror_reader")
    applied.users.append(name)

    def connect():
        return _connect(applied.cfg, db, user=name, password=pw)

    owner = _uid()
    svc = MirrorReadService(MirrorReadRepository(connect, db))
    try:
        yield World(
            applied,
            svc,
            MirrorScope(owner, mine, KEY),
            MirrorScope(owner, theirs, KEY),
            run_old,
            batch,
            other_batch,
            (name, pw),
        )
    finally:
        for stmt in statements:
            if stmt.startswith("CREATE ROLE"):
                roles = stmt.split("EXISTS", 1)[1].strip().rstrip(";")
                _exec(admin, f"DROP ROLE IF EXISTS {roles}")
        admin.close()


def test_live_capabilities_latest_revision_binding_scoped(world: World) -> None:
    body = world.svc.capabilities(world.scope)
    got = {r["resource"]: r for r in body["data"]}
    assert set(got) == {"positions", "orders"}
    assert got["positions"]["observed_revision"] == 2
    assert got["positions"]["support_state"] == "verified_supported"
    assert got["positions"]["account_ref"] == account_ref(
        KEY, world.scope.binding_id, REMOTE
    )
    assert len(world.svc.capabilities(world.other)["data"]) == 1
    page = world.svc.capabilities(world.scope, limit=1)
    nxt = world.svc.capabilities(
        world.scope, cursor=page["pagination"]["next_cursor"], limit=1
    )
    assert {page["data"][0]["resource"], nxt["data"][0]["resource"]} == set(got)


def test_live_coverage_and_filter(world: World) -> None:
    rows = world.svc.coverage(world.scope)["data"]
    assert [r["resource"] for r in rows] == ["balances_v2", "positions_all"]
    assert rows[0]["window_start"] is None  # sentinel date
    assert rows[0]["receipt_id"] == world.batch
    only = world.svc.coverage(world.scope, resource="positions_all")["data"]
    assert len(only) == 1
    page = world.svc.coverage(world.scope, limit=1)
    rest = world.svc.coverage(
        world.scope, cursor=page["pagination"]["next_cursor"], limit=1
    )
    assert rest["data"][0]["resource"] == "positions_all"


def test_live_sync_status_and_receipt(world: World) -> None:
    body = world.svc.sync_status(world.scope)
    assert [r["state"] for r in body["data"]] == ["failed", "queued", "complete"]
    assert body["data"][0]["queued_at"] == "2026-12-17T08:00:00.654321Z"
    counts = body["meta"]["summary"]["state_counts"]
    assert counts == {"complete": 1, "failed": 1, "queued": 1}
    assert body["meta"]["summary"]["last_success_at"] == "2026-12-16T08:00:00Z"
    assert body["data"][2]["counters"] == {"pages": 3}
    paged, cursor = [], None
    for _ in range(4):
        page = world.svc.sync_status(world.scope, cursor=cursor, limit=1)
        paged += [r["id"] for r in page["data"]]
        cursor = page["pagination"]["next_cursor"]
        if cursor is None:
            break
    assert paged == [r["id"] for r in body["data"]]
    assert paged[-1] == world.run_ok
    text = json.dumps(body)
    assert REMOTE not in text and world.scope.binding_id not in text

    rec = world.svc.receipt(world.scope, world.batch)["data"]
    assert rec["completion_state"] == "complete_empty"
    assert rec["has_payload_set"] is False
    with pytest.raises(errors.NotFound):
        world.svc.receipt(world.scope, world.other_batch)


def test_live_reader_role_cannot_read_payloads(world: World) -> None:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    name, pw = world.reader
    conn = _connect(world.schemas.cfg, world.schemas.mirror_db, user=name, password=pw)
    try:
        with pytest.raises(pymysql.MySQLError):
            _exec(conn, "SELECT ciphertext FROM source_payloads")
    finally:
        conn.close()


def test_live_wrong_schema_or_dead_server_is_unavailable(world: World) -> None:
    svc = MirrorReadService(
        MirrorReadRepository(
            lambda: _connect(world.schemas.cfg, world.schemas.core_db),
            world.schemas.mirror_db,
        )
    )
    with pytest.raises(errors.Unavailable):
        svc.coverage(world.scope)

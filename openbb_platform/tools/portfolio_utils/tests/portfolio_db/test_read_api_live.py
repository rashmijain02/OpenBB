"""Opt-in live test: canonical read API against a THROWAWAY MySQL 8 (#1560).

Reuses the DDL smoke harness (``test_ddl_live_smoke``): the real canonical
migrations are applied as ``pdp_migrator`` with the real grant text, then the
API reads as a user holding only the ``pdp_reader`` role. Skipped unless
``PDP_DDL_SMOKE_DSN`` (or ``PDP_DDL_SMOKE_*``) names a loopback, non-3306
server, e.g.::

    docker run -d --rm --name pdp-read-api -p 127.0.0.1:34010:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34010' pytest -m integration \
        tests/portfolio_db/test_read_api_live.py

All rows are synthetic; schemas and users are dropped afterwards.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: D103, F401, F811, S608

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import ReadService

from .test_ddl_live_smoke import (  # fixtures are re-exported on purpose
    Schemas,
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _owner,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 17, 12, 0, 0)
T_OBSERVED = "2026-12-17 07:30:00"
T_GEN1 = "2026-12-17 08:00:00"


@dataclass
class World:
    """Seeded throwaway schema plus a reader-only service."""

    schemas: Schemas
    svc: ReadService
    owner: str
    other_owner: str
    account: str
    deposit: str
    other_account: str
    gen1: str


def _instrument(conn, db, owner, symbol, ccy="USD") -> str:
    iid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.instruments (id, owner_id, kind, primary_symbol, currency)"
        " VALUES (%s,%s,'equity',%s,%s)",
        (iid, owner, symbol, ccy),
    )
    return iid


def _snapshot(conn, db, owner, account, resource, completeness, rows) -> str:
    sid = _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.account_snapshots (id, owner_id, account_id, resource,"
        " source_kind, valid_as_of, observed_at, completeness, row_count,"
        " candidate_sha256, source_ref) VALUES (%s,%s,%s,%s,'snaptrade',%s,%s,%s,%s,"
        " SHA2(%s,256),'batch:synthetic')",
        (
            sid,
            owner,
            account,
            resource,
            T_OBSERVED,
            T_OBSERVED,
            completeness,
            rows,
            sid,
        ),
    )
    return sid


def _publish(conn, db, owner, account, resource, snap, number, at, marker=1) -> str:
    rid, gid = _uid(), _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.ingest_receipts (id, owner_id, candidate_sha256,"
        " source_kind, target, policy_epoch, record_counts, status, committed_at)"
        " VALUES (%s,%s,SHA2(%s,256),'snaptrade',%s,1,'{}','committed',%s)",
        (rid, owner, rid, resource, at),
    )
    _exec(
        conn,
        f"INSERT INTO `{db}`.canonical_generations (id, owner_id, account_id,"
        " resource, generation_no, snapshot_id, receipt_id, valid_as_of,"
        " published_at, effective_marker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (gid, owner, account, resource, number, snap, rid, at, at, marker),
    )
    if marker == 1:  # #1643: what the publisher records for as-of reads
        _exec(
            conn,
            f"UPDATE `{db}`.canonical_generation_intervals SET in_force_to=%s"
            " WHERE owner_id=%s AND account_id=%s AND resource=%s"
            " AND in_force_to IS NULL",
            (at, owner, account, resource),
        )
        _exec(
            conn,
            f"INSERT INTO `{db}`.canonical_generation_intervals (owner_id,"
            " account_id, resource, generation_id, generation_no, in_force_from,"
            " opened_by) VALUES (%s,%s,%s,%s,%s,%s,'publish')",
            (owner, account, resource, gid, number, at),
        )
    return gid


def _position(conn, db, owner, snap, instrument, units, mv, ccy="USD") -> None:
    _exec(
        conn,
        f"INSERT INTO `{db}`.position_snapshots (owner_id, snapshot_id, instrument_id,"
        " position_discriminator, row_kind, units, units_state, market_value,"
        " market_value_state, price_state, cost_basis_total_state, currency)"
        " VALUES (%s,%s,%s,'','position',%s,'value',%s,%s,'unsupported','null',%s)",
        (
            owner,
            snap,
            instrument,
            units,
            mv,
            "value" if mv is not None else "absent",
            ccy,
        ),
    )


@pytest.fixture
def world(applied: Schemas) -> Iterator[World]:
    db = applied.core_db
    admin = applied.admin(db)
    try:
        owner = _owner(admin, db, "synthetic-a")
        other = _owner(admin, db, "synthetic-b")
        hh, hh_b = _household(admin, db, owner, "hh-a"), _household(
            admin, db, other, "hh-b"
        )
        account = _account(admin, db, owner, hh, "Synthetic ****1")
        other_account = _account(admin, db, other, hh_b, "Synthetic ****2")
        deposit = _uid()
        _exec(
            admin,
            f"INSERT INTO `{db}`.accounts (id, owner_id, household_id, account_kind,"
            " institution, masked_label, base_currency) VALUES"
            " (%s,%s,%s,'deposit','inst','Synthetic ****3','USD')",
            (deposit, owner, hh),
        )
        snap = _snapshot(admin, db, owner, account, "positions", "complete", 3)
        for sym, units, mv, ccy in (
            ("SYNA", "10.5", "0", "USD"),
            ("SYNB", "0.000000000001", "1234567890123456.12345678", "USD"),
            ("SYNC", "3", None, "XXX"),
        ):
            ins = _instrument(admin, db, owner, sym, ccy)
            _position(admin, db, owner, snap, ins, units, mv, ccy)
        gen1 = _publish(admin, db, owner, account, "positions", snap, 1, T_GEN1)
        empty = _snapshot(admin, db, owner, account, "balances", "complete_empty", 0)
        _publish(admin, db, owner, account, "balances", empty, 1, T_GEN1)
        snap_b = _snapshot(admin, db, other, other_account, "positions", "complete", 1)
        _position(
            admin, db, other, snap_b, _instrument(admin, db, other, "SYNZ"), "1", "1"
        )
        _publish(admin, db, other, other_account, "positions", snap_b, 1, T_GEN1)

        user, password = _user_for(admin, applied.cfg, applied.tag, "reader")
        applied.users.append(user)

        def connect():
            conn = _connect(applied.cfg, db, user=user, password=password)
            conn.autocommit(False)
            return conn

        svc = ReadService(PortfolioReadRepository(connect, db), clock=lambda: NOW)
        yield World(applied, svc, owner, other, account, deposit, other_account, gen1)
    finally:
        admin.close()


def test_live_hit_exact_decimals_vstate_and_xxx(world: World) -> None:
    env = world.svc.read_resource(world.owner, world.account, "positions")
    assert env["cache_state"] == "hit"
    by = {r["symbol"]: r for r in env["data"]}
    assert by["SYNA"]["units"] == "10.500000000000"
    assert by["SYNA"]["market_value"] == "0.00000000"  # real zero, not null
    assert by["SYNB"]["units"] == "0.000000000001"
    assert by["SYNB"]["market_value"] == "1234567890123456.12345678"
    assert (by["SYNC"]["market_value"], by["SYNC"]["market_value_state"]) == (
        None,
        "absent",
    )
    assert by["SYNA"]["price_state"] == "unsupported"
    assert by["SYNA"]["cost_basis_total_state"] == "null"
    assert by["SYNC"]["currency"] == "XXX"
    assert env["meta"]["generation"]["id"] == world.gen1


def test_live_owner_scoping_hides_other_owner(world: World) -> None:
    with pytest.raises(errors.NotFound):
        world.svc.read_resource(world.owner, world.other_account, "positions")
    accounts = world.svc.list_accounts(world.owner)["data"]
    assert world.other_account not in {a["id"] for a in accounts}
    assert len(accounts) == 2


def test_live_cache_states(world: World) -> None:
    svc = world.svc
    assert svc.read_resource(world.owner, world.account, "balances")["cache_state"] == (
        "verified-empty"
    )
    miss = svc.read_resource(world.owner, world.account, "activities")
    assert (miss["cache_state"], miss["data"], miss["meta"]["coverage"]) == (
        "miss",
        None,
        None,
    )
    assert svc.read_resource(world.owner, world.deposit, "positions")[
        "cache_state"
    ] == ("unsupported")


def test_live_generation_switch_refused_and_as_of_stable(world: World) -> None:
    db = world.schemas.core_db
    first = world.svc.read_resource(world.owner, world.account, "positions", limit=2)
    assert len(first["data"]) == 2
    cursor = first["pagination"]["next_cursor"]

    admin = world.schemas.admin(db)
    try:  # publisher switches the effective generation (as FS-029 will)
        t2 = "2026-12-17 10:00:00"
        snap2 = _snapshot(
            admin, db, world.owner, world.account, "positions", "complete", 1
        )
        _position(
            admin, db, world.owner, snap2,
            _instrument(admin, db, world.owner, "SYND"), "1", "1",
        )  # fmt: skip
        _exec(
            admin,
            f"UPDATE `{db}`.canonical_generations SET effective_marker=NULL,"
            " superseded_at=%s WHERE id=%s",
            (t2, world.gen1),
        )
        gen2 = _publish(
            admin, db, world.owner, world.account, "positions", snap2, 2, t2
        )
    finally:
        admin.close()

    with pytest.raises(errors.GenerationChanged):
        world.svc.read_resource(
            world.owner, world.account, "positions", cursor=cursor, limit=2
        )
    now = world.svc.read_resource(world.owner, world.account, "positions")
    assert now["meta"]["generation"]["id"] == gen2
    assert [r["symbol"] for r in now["data"]] == ["SYND"]
    then = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
    old = world.svc.read_resource(world.owner, world.account, "positions", as_of=then)
    assert old["meta"]["generation"]["id"] == world.gen1
    assert len(old["data"]) == 3


def test_live_reader_role_cannot_write(world: World) -> None:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    repo = world.svc._repo  # pylint: disable=protected-access
    conn = repo._connect()  # pylint: disable=protected-access
    try:
        with pytest.raises(pymysql.MySQLError):
            _exec(conn, "DELETE FROM canonical_generations")
        with pytest.raises(pymysql.MySQLError):
            _exec(conn, "SELECT secret_ref FROM connector_bindings")
    finally:
        conn.close()


def _activity_with_revision(conn, db, owner, account, day, amount) -> tuple[str, str]:
    aid, rid = _uid(), _uid()
    _exec(
        conn,
        f"INSERT INTO `{db}`.activities (id, owner_id, account_id, activity_class,"
        " trade_date, status) VALUES (%s,%s,%s,'dividend',%s,'staged')",
        (aid, owner, account, day),
    )
    _revision(conn, db, owner, aid, rid, 1, amount)
    _exec(
        conn,
        f"UPDATE `{db}`.activities SET status='effective', effective_revision_id=%s"
        " WHERE id=%s",
        (rid, aid),
    )
    return aid, rid


def _revision(conn, db, owner, activity, rid, number, amount, supersedes=None):
    _exec(
        conn,
        f"INSERT INTO `{db}`.activity_revisions (id, owner_id, activity_id,"
        " revision_no, valid_as_of, observed_at, original_type, amount,"
        " amount_state, currency, content_sha256, supersedes_revision_id)"
        " VALUES (%s,%s,%s,%s,%s,%s,'DIV',%s,'value','USD',SHA2(%s,256),%s)",
        (rid, owner, activity, number, T_OBSERVED, T_OBSERVED, amount, rid, supersedes),
    )


def test_live_activity_correction_mid_pagination_refused(world: World) -> None:
    db = world.schemas.core_db
    admin = world.schemas.admin(db)
    try:
        ids = [
            _activity_with_revision(
                admin, db, world.owner, world.account, f"2026-11-0{d}", "1.25"
            )
            for d in (1, 2, 3)
        ]
        _publish(admin, db, world.owner, world.account, "activities", None, 1, T_GEN1)
    finally:
        admin.close()
    first = world.svc.read_resource(world.owner, world.account, "activities", limit=2)
    assert [r["amount"] for r in first["data"]] == ["1.25000000", "1.25000000"]
    cursor = first["pagination"]["next_cursor"]
    nxt = world.svc.read_resource(
        world.owner, world.account, "activities", cursor=cursor, limit=2
    )
    assert len(nxt["data"]) == 1  # unchanged set: pages continue

    admin = world.schemas.admin(db)
    try:  # correction: revision 2 of the first activity, same generation
        activity, old = ids[0]
        new = _uid()
        _revision(admin, db, world.owner, activity, new, 2, "9.5", supersedes=old)
        _exec(
            admin,
            f"UPDATE `{db}`.activities SET effective_revision_id=%s WHERE id=%s",
            (new, activity),
        )
    finally:
        admin.close()
    with pytest.raises(errors.GenerationChanged):
        world.svc.read_resource(
            world.owner, world.account, "activities", cursor=cursor, limit=2
        )


def test_live_excluded_account_is_not_found(world: World) -> None:
    db = world.schemas.core_db
    admin = world.schemas.admin(db)
    try:
        _exec(
            admin,
            f"UPDATE `{db}`.accounts SET lifecycle='excluded' WHERE id=%s",
            (world.account,),
        )
    finally:
        admin.close()
    with pytest.raises(errors.NotFound):
        world.svc.get_account(world.owner, world.account)
    with pytest.raises(errors.NotFound):
        world.svc.read_resource(world.owner, world.account, "positions")

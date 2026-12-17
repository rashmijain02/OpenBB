"""FS-010 (#1550): behavioural trigger tests against a THROWAWAY MySQL.

Opt-in: skipped unless ``PDP_DDL_SMOKE_HOST/PORT/USER/PASSWORD`` point at a
loopback, non-3306 server (e.g. ``docker run -p 127.0.0.1:34001:3306
mysql:8.4``). Lives outside ``tests/snaptrade`` so the autouse socket block of
that folder does not apply to it, and nothing else is opted out.

The test creates and drops ``openbb_snaptrade_cache`` on that server, so it
refuses anything that is not loopback or is on the default port.
"""

# pylint: disable=redefined-outer-name
from __future__ import annotations

import os
import re

import pytest
from portfolio_utils.snaptrade_cache import migrate_source_mirror as mm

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


@pytest.fixture(scope="module")
def conn(_pymysql_guard_lifted):
    cfg = _settings()
    c = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True)
    cur = c.cursor()
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    cur.execute(f"CREATE DATABASE {DB} CHARACTER SET utf8mb4")
    cur.execute(f"USE {DB}")
    cur.execute("SET SESSION sql_mode = ''")
    cur.execute("SET SESSION foreign_key_checks = 0")
    for stmt in mm.statements():
        cur.execute(stmt.sql)
    yield c
    cur.execute(f"DROP DATABASE IF EXISTS {DB}")
    c.close()


_COUNTER = iter(range(1, 10**9))


def _fill(cur, table: str, overrides: dict) -> int:
    """INSERT one row, giving every required column a plausible value."""
    cur.execute(
        "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE FROM "
        "information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
        "AND IS_NULLABLE='NO' AND COLUMN_DEFAULT IS NULL "
        "AND EXTRA NOT LIKE %s",
        (DB, table, "%auto_increment%"),
    )
    values = dict(overrides)
    for name, dtype, ctype in cur.fetchall():
        if name in values:
            continue
        n = next(_COUNTER)
        if name.endswith("_state"):
            values[name] = "absent"
        elif dtype == "enum":
            values[name] = re.match(r"enum\('([^']*)'", ctype).group(1)
        elif dtype in ("char", "varchar"):
            values[name] = f"x{n}"
        elif dtype in ("int", "bigint", "smallint", "decimal"):
            values[name] = n
        elif dtype == "datetime":
            values[name] = "2026-01-01 00:00:00"
        elif dtype == "json":
            values[name] = "{}"
        else:
            values[name] = f"x{n}"
    cols = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    cur.execute(
        f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values())
    )
    return cur.lastrowid


def _batch(cur, committed: bool = False) -> str:
    bid = f"b{next(_COUNTER)}"
    _fill(cur, "source_snapshot_batches", {"id": bid, "completion_state": "open"})
    if committed:
        cur.execute(
            "UPDATE source_snapshot_batches SET completion_state='complete', "
            "row_count=1, content_sha256=%s, committed_at='2026-01-02 00:00:00' "
            "WHERE id=%s",
            ("h" * 64, bid),
        )
    return bid


def _rejected(cur, sql: str, params=()):
    with pytest.raises(pymysql.err.OperationalError) as err:
        cur.execute(sql, params)
    assert err.value.args[0] == 1644  # SIGNAL SQLSTATE '45000'


def test_batch_insert_already_committed_rejected(conn):
    cur = conn.cursor()
    with pytest.raises(pymysql.err.OperationalError) as err:
        _fill(
            cur,
            "source_snapshot_batches",
            {
                "id": "bad1",
                "completion_state": "open",
                "committed_at": "2026-01-02 00:00:00",
            },
        )
    assert err.value.args[0] == 1644
    _batch(cur)  # an open batch still inserts


def test_observation_into_committed_batch_rejected(conn):
    cur = conn.cursor()
    open_b, done_b = _batch(cur), _batch(cur, committed=True)
    _fill(cur, "source_payload_observations", {"batch_id": open_b})
    with pytest.raises(pymysql.err.OperationalError) as err:
        _fill(cur, "source_payload_observations", {"batch_id": done_b})
    assert err.value.args[0] == 1644


def test_erased_payload_is_immutable(conn):
    cur = conn.cursor()
    pid = _fill(cur, "source_payloads", {"ciphertext": b"secret"})
    _rejected(
        cur,
        "UPDATE source_payloads SET erased_at=NOW(6), ciphertext=%s WHERE id=%s",
        (b"still-secret", pid),
    )
    _rejected(
        cur, "UPDATE source_payloads SET erased_at=NOW(6) WHERE id=%s", (pid,)
    )  # erasing without emptying the ciphertext
    cur.execute(
        "UPDATE source_payloads SET erased_at=NOW(6), ciphertext=%s WHERE id=%s",
        (b"", pid),
    )
    _rejected(cur, "UPDATE source_payloads SET ciphertext=%s WHERE id=%s", (b"x", pid))
    _rejected(cur, "UPDATE source_payloads SET erased_at=NULL WHERE id=%s", (pid,))
    _rejected(cur, "UPDATE source_payloads SET key_id=key_id WHERE id=%s", (pid,))
    _rejected(cur, "DELETE FROM source_payloads WHERE id=%s", (pid,))


def test_child_cannot_move_into_or_out_of_committed_batch(conn):
    cur = conn.cursor()
    open_b = _batch(cur)
    child_b = _batch(cur)
    done_b = _batch(cur, committed=True)
    table = "source_balance_snapshots"
    rid = _fill(cur, table, {"batch_id": child_b})
    # into a committed batch
    _rejected(cur, f"UPDATE {table} SET batch_id=%s WHERE id=%s", (done_b, rid))
    # insert into a committed batch
    with pytest.raises(pymysql.err.OperationalError) as err:
        _fill(cur, table, {"batch_id": done_b})
    assert err.value.args[0] == 1644
    # out of a committed batch (commit child_b, then try to move/delete)
    cur.execute(
        "UPDATE source_snapshot_batches SET completion_state='complete', "
        "row_count=1, content_sha256=%s, committed_at='2026-01-02 00:00:00' "
        "WHERE id=%s",
        ("h" * 64, child_b),
    )
    _rejected(cur, f"UPDATE {table} SET batch_id=%s WHERE id=%s", (open_b, rid))
    _rejected(cur, f"DELETE FROM {table} WHERE id=%s", (rid,))


def test_committed_batch_delete_and_update_rejected(conn):
    cur = conn.cursor()
    bid = _batch(cur, committed=True)
    _rejected(cur, "DELETE FROM source_snapshot_batches WHERE id=%s", (bid,))
    _rejected(
        cur, "UPDATE source_snapshot_batches SET page_count=9 WHERE id=%s", (bid,)
    )

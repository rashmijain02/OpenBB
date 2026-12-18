"""Opt-in live test: the erasure-era marker and the pre-#1643 flag ``p`` (#1751).

On MySQL 8.4, every writer as its own restricted role and every read as
``pdp_reader``:

* a backfill-only owner whose SnapTrade-only chain is erased by the current
  code (no generation left, so no ``erasure_restore`` interval) gets
  ``erasure_era = 'intervals'`` and ``p = 0``;
* a genuine pre-#1643 erasure (the erased generation had no interval) gets
  ``'unproven'`` and keeps ``p = 1``;
* a tombstone that exists before ``migrate_erasure_era`` is applied stays
  ``'unproven'`` after it (no back-fill), so ``p = 1``;
* the marker is write-once (the append-only UPDATE trigger), and an
  undeclared trigger on the tombstones makes ``--apply`` refuse (#1727).

Same gating as ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:<port>' pytest -m integration
        tests/portfolio_db/test_erasure_era_live_1751.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,protected-access
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import migrate_erasure_era as mee

from .test_ddl_live_smoke import (
    _exec,
    _offline,
    _rejected,
    _run_portfolio,
    _scoped,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_generation_intervals_live import (
    _gap,
    _old_code_then_backfill,
    _p_flag,
    _run_backfill,
    intervals,
    intervals_by_start,
    publish,
)
from .test_pointer_rollback_live import Env
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration


def _eras(w: World) -> list[str]:
    return [
        r[0]
        for r in _exec(
            w.admin(),
            f"SELECT {mee.COLUMN} FROM erasure_tombstones WHERE owner_id=%s",
            (w.owner,),
        ).fetchall()
    ]


def _snaptrade_only_then_backfill(w: World, monkeypatch) -> Env:
    """Publish one SnapTrade generation with code that ignores the interval
    table, then backfill: the owner's only intervals are ``backfill`` rows.
    """
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        intervals as iv,
    )

    e = Env(w)
    with monkeypatch.context() as old_code:
        old_code.setattr(iv, "move", lambda _cur, _chain, at, *_a, **_k: at)
        publish(e, 0, "snaptrade")
    assert intervals(w) == []
    _run_backfill(w, monkeypatch, "--apply", "--yes")
    assert {h[4] for h in intervals(w)} == {"backfill"}
    return e


def test_erasure_leaving_no_generation_is_marked_and_clears_p(
    world: World, monkeypatch
):
    """#1751: no generation is left, so no restore interval is written; the
    tombstone's marker (not interval timing) clears ``p``.
    """
    w = world
    _snaptrade_only_then_backfill(w, monkeypatch)
    assert _p_flag(w) == 0  # no tombstone yet
    _gap()
    assert _erase(w, control_for(w), _store(w))["status"] == "erased"
    assert not w.effective()  # nothing left on the chain
    rows = intervals_by_start(w, w.account)
    assert {h[4] for h in rows} == {"backfill"}  # no erasure_restore row
    assert all(h[0] is None for h in rows)  # the period is kept as erased
    assert _eras(w) == [mee.PROVEN]
    assert _p_flag(w) == 0


def test_genuine_pre_1643_erasure_is_unproven_and_keeps_p(world: World, monkeypatch):
    """#1751 guard: the erased generation had no interval, so the eraser cannot
    prove the erasure is recorded: ``'unproven'`` and ``p = 1``.
    """
    w = world
    _old_code_then_backfill(w, monkeypatch, erase_before=True)
    assert _eras(w) == [mee.DEFAULT]
    assert _p_flag(w) == 1


def _unapply(w: World) -> None:
    """Return the schema to before ``migrate_erasure_era`` (admin DDL)."""
    admin = w.admin()
    _exec(admin, f"ALTER TABLE erasure_tombstones DROP COLUMN {mee.COLUMN}")
    _exec(
        admin,
        "DELETE FROM schema_migrations WHERE name=%s AND version=%s",
        (mee.MIGRATION_NAME, mee.MIGRATION_VERSION),
    )


def _reapply(w: World) -> int:
    code = _run_portfolio(w.s, mee.MIGRATION)
    if code == 0:
        lines: list[str] = []
        assert mee.run(["--emit-grants=tables"], out=lines.append) == 0
        for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
            _exec(w.admin(), stmt)
    return code


def test_existing_tombstone_stays_unproven_after_the_migration(
    world: World, monkeypatch
):
    """#1751: a tombstone written before the column existed is never marked
    (it cannot be proven), so ``p`` stays 1 for a backfill-only owner.
    """
    w = world
    _snaptrade_only_then_backfill(w, monkeypatch)
    _unapply(w)
    _exec(  # an erasure recorded before #1751 (old INSERT, no marker column)
        w.admin(),
        "INSERT INTO erasure_tombstones (id, owner_id, provider, binding_id,"
        " secret_ref_sha256, preview_sha256, erased_counts, erased_at)"
        " VALUES (%s,%s,'snaptrade',%s,%s,%s,'{}',NOW(6))",
        (_uid(), w.owner, _uid(), "0" * 64, "1" * 64),
    )
    assert _reapply(w) == 0
    assert _eras(w) == [mee.DEFAULT]
    assert _p_flag(w) == 1
    assert _reapply(w) == 0  # re-run is a recorded no-op


def test_marker_is_write_once(world: World, monkeypatch):
    w = world
    _snaptrade_only_then_backfill(w, monkeypatch)
    _exec(
        w.admin(),
        "INSERT INTO erasure_tombstones (id, owner_id, provider, binding_id,"
        " secret_ref_sha256, preview_sha256, erased_counts, erased_at)"
        " VALUES (%s,%s,'snaptrade',%s,%s,%s,'{}',NOW(6))",
        (_uid(), w.owner, _uid(), "0" * 64, "1" * 64),
    )
    _rejected(
        w.admin(),
        f"UPDATE erasure_tombstones SET {mee.COLUMN}='{mee.PROVEN}'",
        code=1644,
    )
    assert _eras(w) == [mee.DEFAULT]


def test_undeclared_tombstone_trigger_refuses_the_apply(world: World):
    """#1727/#1754: a planted trigger on the tombstones stops ``--apply``
    before the ALTER (the column is not added, the version not recorded).
    """
    w = world
    _unapply(w)
    admin = w.admin()
    _exec(
        admin,
        "CREATE TRIGGER trg_erasure_tombstones_planted BEFORE INSERT ON "
        "erasure_tombstones FOR EACH ROW SET @planted = 1",
    )
    try:
        assert _run_portfolio(w.s, mee.MIGRATION) == 2
        found = _exec(
            admin,
            "SELECT COUNT(*) FROM information_schema.COLUMNS WHERE "
            "TABLE_SCHEMA=DATABASE() AND TABLE_NAME='erasure_tombstones' "
            "AND COLUMN_NAME=%s",
            (mee.COLUMN,),
        ).fetchone()[0]
        assert found == 0
    finally:
        _exec(admin, "DROP TRIGGER IF EXISTS trg_erasure_tombstones_planted")
    assert _reapply(w) == 0

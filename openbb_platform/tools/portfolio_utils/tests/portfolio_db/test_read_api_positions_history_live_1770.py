"""Opt-in live test: the positions-history route's SQL on MySQL 8.4 (#1770).

The writers run as their restricted roles (``pdp_publisher``,
``pdp_pointer_rollback``, ``pdp_eraser``) on the real schema and migrations;
the series is read by ``ReadService.positions_history`` as ``pdp_reader``.
Covers owner scoping, the #1659 rolled-away exclusion and the #1658 erasure
canary (an erased generation never appears).

Same gating as ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm -p 127.0.0.1:<port>:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_PORT=<port> PDP_DDL_SMOKE_PASSWORD=<random> pytest -m integration \
        tests/portfolio_db/test_read_api_positions_history_live_1770.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

import dataclasses
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import ReadService

from . import test_snapshot_publisher_live as sl
from .test_ddl_live_smoke import (
    _account,
    _exec,
    _household,
    _offline,
    _owner,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_generation_intervals_live import _gap, publish, rollback
from .test_pointer_rollback_live import Env
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

CANARY = "987654.32"
OTHER_CANARY = "555555.55"


def _history(w: World, owner: str) -> dict:
    svc = ReadService(PortfolioReadRepository(w.reader_conn, w.s.core_db))
    return svc.positions_history(owner)


def _other_owner(w: World) -> World:
    """Create a second owner in the same store with one published CSV generation."""
    admin = w.admin()
    db = w.s.core_db
    owner = _owner(admin, db, f"o2{w.s.tag}")
    account = _account(admin, db, owner, _household(admin, db, owner, "h2"), "B 2")
    inst = _uid()
    _exec(
        admin,
        "INSERT INTO instruments (id, owner_id, kind, primary_symbol, currency)"
        " VALUES (%s,%s,'equity','ZZZ','USD')",
        (inst, owner),
    )
    _exec(
        admin,
        "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
        " VALUES (%s, 1, NOW(6), 'consent')",
        (owner,),
    )
    other = dataclasses.replace(w, owner=owner, account=account, inst=[inst])
    res = other.publish(
        sl.cand(
            other,
            [sl.pos(inst, "3", OTHER_CANARY)],
            source_kind="csv_import",
        )
    )
    assert res.generation_id, res
    return other


def test_live_history_scopes_owner_excludes_rolled_away_and_erased(world: World):
    e = Env(world)
    w = e.w
    control = control_for(w)
    other = _other_owner(w)
    other_gid = other.effective()[0][0]
    g1 = publish(e, 0, "csv_import")
    g2 = publish(e, 1, "csv_import")
    rollback(e, g1, g2)  # the owner rolled back from g2
    _gap()
    g3 = w.publish(
        sl.cand(
            w,
            [sl.pos(w.inst[0], "10", CANARY)],
            as_of=sl.T0 + timedelta(days=2),
            source_kind="snaptrade",
        )
    ).generation_id
    assert g3 and e.effective_id() == g3

    before = _history(w, w.owner)
    assert [p["generation_ids"] for p in before["data"]] == [[g1], [g3]]
    assert Decimal(before["data"][1]["total_current_value"]) == Decimal(
        CANARY
    )  # the canary is live
    assert before["meta"]["rolled_back_excluded"] == 1  # g2, counted only
    text = json.dumps(before)
    assert g2 not in text
    # owner scoping: the other owner's generation and values never appear ...
    assert other_gid not in text and OTHER_CANARY not in text
    # ... though that owner reads its own series from the same store
    mine = _history(w, other.owner)
    assert [p["generation_ids"] for p in mine["data"]] == [[other_gid]]
    assert Decimal(mine["data"][0]["total_current_value"]) == Decimal(OTHER_CANARY)

    _gap()
    assert _erase(w, control, _store(w))["status"] == "erased"
    assert e.effective_id() == g1  # #1658: the owner's rollback is restored

    after = _history(w, w.owner)
    text = json.dumps(after)
    assert g3 not in text and CANARY not in text  # erased: never served
    assert [p["generation_ids"] for p in after["data"]] == [[g1]]
    assert after["meta"]["generation_ids"] == [g1]
    assert after["meta"]["rolled_back_excluded"] == 1  # rollback kept in force
    assert g2 not in text and other_gid not in text
    assert after["cache_state"] == "hit"

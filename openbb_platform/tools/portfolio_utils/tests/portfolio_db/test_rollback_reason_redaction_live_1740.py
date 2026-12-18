"""Opt-in live test: redact pre-#1714 raw rollback reasons on MySQL 8.4 (#1740).

Builds the #1640 world (``test_pointer_rollback_live.Env``), writes one decision
with a raw reason the way the owner route did before #1714, then runs
``redact_rollback_reasons`` as the migrator (the trigger's definer) with the
owner's emitted column grants. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306, scratch schemas)::

    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:<port>' pytest -m integration \
        tests/portfolio_db/test_rollback_reason_redaction_live_1740.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import json

import pytest
from portfolio_utils.portfolio_db import (
    migrate_pointer_rollback as mr,
    redact_rollback_reasons as rr,
)
from portfolio_utils.portfolio_db.operator_auth import reason_text_digest

from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _rejected,
    _scoped,
    applied,
    schemas,
    smoke,
)
from .test_pointer_rollback_live import ER_SIGNAL, REASON, Env
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration


def _row(w: World, decision_id: str):
    return _exec(
        w.admin(),
        f"SELECT reason, decision_sha256 FROM {mr.TABLE} WHERE id=%s",
        (decision_id,),
    ).fetchone()


def test_redaction_rewrites_raw_reasons_and_keeps_the_table_append_only(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    e = Env(world)
    w = e.w
    g1 = e.publish(0, source="csv_import").generation_id
    g2 = e.publish(1).generation_id
    e.connector("paused")
    out = e.rollback(g1, g2)  # pre-#1714 shape: the raw reason is stored
    reason, sha = _row(w, out.decision_id)
    assert reason == REASON

    # the script runs against the scratch schema as the migrator
    monkeypatch.setattr(mr, "DB", w.s.core_db)
    user, password = w.s.migrator

    def connect(_database: str):
        conn = _connect(w.s.cfg, w.s.core_db, user=user, password=password)
        conn.autocommit(False)
        return conn

    def run(*argv: str) -> tuple[int, dict]:
        lines: list[str] = []
        code = rr.run(list(argv), connect=connect, out=lines.append)
        assert REASON not in "".join(lines)
        return code, json.loads(lines[-1])

    # without the owner's column grants the migrator cannot read the reasons
    code, body = run()
    assert code == 1 and "errno=114" in body["error"]  # 1142 or 1143

    lines: list[str] = []
    assert rr.run(["--emit-grants"], out=lines.append) == 0
    db = w.s.core_db
    grant, revoke = _scoped("\n".join(lines), w.s.tag, db, db)
    _exec(w.admin(), grant)

    assert run() == (0, {"applied": False, "rows": 1, "raw_reasons": 1, "redacted": 0})
    assert _row(w, out.decision_id) == (REASON, sha)

    code, body = run("--apply", "--yes")
    assert (code, body) == (
        0,
        {
            "applied": True,
            "rows": 1,
            "raw_reasons": 1,
            "redacted": 1,
            "remaining_raw": 0,
        },
    )
    # same value the CLI / route store today; decision_sha256 left as written
    assert _row(w, out.decision_id) == (f"sha256:{reason_text_digest(REASON)}", sha)

    # the trigger is back, identical (the dry run re-verifies it) and refusing
    assert run()[1] == {"applied": False, "rows": 1, "raw_reasons": 0, "redacted": 0}
    _rejected(w.admin(), f"UPDATE {mr.TABLE} SET reason='x'", code=ER_SIGNAL)
    _rejected(w.admin(), f"DELETE FROM {mr.TABLE}", code=ER_SIGNAL)
    # a second --apply has nothing to do and runs no DDL
    assert run("--apply", "--yes")[1]["redacted"] == 0

    # crash recovery: the trigger dropped and never re-created
    assert run("--restore-trigger", "--yes") == (2, {"refused": "trigger_present"})
    _exec(w.admin(), f"DROP TRIGGER {rr.TRIGGER.name}")
    assert run() == (2, {"refused": "trigger_missing"})
    assert run("--restore-trigger", "--yes") == (
        0,
        {"restored": True, "trigger": rr.TRIGGER.name},
    )
    assert run()[0] == 0  # verified identical again (definer = migrator)
    _rejected(w.admin(), f"UPDATE {mr.TABLE} SET reason='x'", code=ER_SIGNAL)

    _exec(w.admin(), revoke)
    assert run()[0] == 1  # grants revoked again

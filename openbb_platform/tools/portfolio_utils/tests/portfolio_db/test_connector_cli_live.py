"""Opt-in live test: operator connector CLI on MySQL 8.4 (#1646, runbook G-3).

Runs :func:`connector_cli.main` against :class:`MySqlControlRepository` as a
user holding only ``pdp_owner_control`` (with ``migrate_lifecycle_channel``
applied as ``pdp_migrator``), and publishes through the snapshot publisher as a
user holding only ``pdp_publisher``. Covers: pause, publish refused, resume,
publish accepted; disconnect locks ``secret_ref``; a dry run writes nothing; a
wrong owner is refused; without the migration the dry run reports
``migration_missing`` (exit 2) and ``--apply`` fails closed.

Same gating as ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, a THROWAWAY
loopback server, never port 3306, scratch schemas dropped). Synthetic data only.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S106,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    connector_cli as cli,
    connector_control as cc,
    migrate_lifecycle_channel as mlc,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp

from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    applied,
    schemas,
    smoke,
)
from .test_publish_fence_live import Snap, control_for, refused
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

OTHER = "00000000-0000-4000-8000-00000000000b"


def _apply_channel(w: World) -> None:
    """Apply the split migration as the pdp_migrator user and drill its guards.

    1. ``--apply``: INSTANT ``ADD COLUMN`` then the COPY ``ADD CONSTRAINT``.
    2. ``--apply`` again: a no-op (``schema_migrations``).
    3. With the version row and the CHECK removed (a run that stopped after the
       columns): the column guard skips, the constraint is added.
    4. With the version row removed again: both guards skip.
    """
    scratch = dataclasses.replace(mlc.MIGRATION, database=w.s.core_db)
    admin = w.admin()

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    def apply() -> str:
        lines: list[str] = []
        assert (
            _migrate.run_migration(
                scratch, ["--apply", "--yes"], connect=connect, out=lines.append
            )
            == 0
        )
        return "\n".join(lines)

    def forget() -> None:
        _exec(
            admin,
            "DELETE FROM schema_migrations WHERE name=%s AND version=%s",
            (mlc.MIGRATION_NAME, mlc.MIGRATION_VERSION),
        )
        admin.commit()

    def checks() -> int:
        return _exec(
            admin,
            "SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS WHERE "
            "CONSTRAINT_SCHEMA=%s AND TABLE_NAME=%s AND CONSTRAINT_NAME=%s "
            "AND CONSTRAINT_TYPE='CHECK'",
            (w.s.core_db, mlc.TABLE, mlc.CONSTRAINT),
        ).fetchone()[0]

    column, check = (t.name for t in mlc.MIGRATION.tables)
    first = apply()
    assert "already present" not in first and checks() == 1, first
    assert "already applied" in apply()
    forget()
    _exec(admin, f"ALTER TABLE {mlc.TABLE} DROP CHECK {mlc.CONSTRAINT}")
    assert checks() == 0
    third = apply()
    assert f"{column} already present" in third, third
    assert f"{check} already present" not in third and checks() == 1, third
    forget()
    fourth = apply()
    assert f"{column} already present" in fourth, fourth
    assert f"{check} already present" in fourth and checks() == 1, fourth


def _cli(w: World, repo, *argv: str, owner: str | None = None) -> tuple[int, dict]:
    lines: list[str] = []
    code = cli.main(
        [argv[0], "--owner", owner or w.owner, *argv[1:]],
        repo=repo,
        environ={cli.OWNER_ID_ENV: w.owner},
        out=lines.append,
    )
    assert len(lines) == 1
    return code, json.loads(lines[0])


def _state(w: World) -> tuple:
    admin = w.admin()
    binding = _exec(
        admin,
        "SELECT state, secret_ref, disconnected_at FROM connector_bindings"
        " WHERE id=%s",
        (w.binding,),
    ).fetchone()
    epochs = _exec(
        admin,
        "SELECT COUNT(*), MAX(epoch) FROM policy_epochs WHERE owner_id=%s",
        (w.owner,),
    ).fetchone()
    events = _exec(admin, "SELECT COUNT(*) FROM connector_lifecycle_events").fetchone()
    consents = _exec(
        admin,
        "SELECT COUNT(*) FROM consent_policies WHERE owner_id=%s"
        " AND revoked_at IS NULL",
        (w.owner,),
    ).fetchone()
    return binding, epochs, events, consents


def test_pause_dry_run_then_apply_fences_publish_and_resume_reopens(
    world: World, tmp_path
):
    w = world
    _apply_channel(w)
    repo = control_for(w).repo
    pub = Snap()
    assert pub.publish(w, 1).outcome == "published"

    before = _state(w)
    code, body = _cli(w, repo, "pause")  # dry run
    assert (code, body["dry_run"], body["to_state"]) == (0, True, "paused")
    assert body["policy_epoch"] == 2
    assert _state(w) == before  # nothing written

    reason = tmp_path / "reason.txt"
    reason.write_text("synthetic drill: rollback step 1\n", encoding="utf-8")
    code, body = _cli(w, repo, "pause", "--reason-file", str(reason), "--apply")
    assert (code, body["to_state"], body["policy_epoch"]) == (0, "paused", 2)
    assert body["status"]["blocked_reason"] == "paused"
    assert refused(lambda: pub.publish(w, 1)) == "policy_epoch_changed"
    assert refused(lambda: pub.publish(w, 2)) == "connector_paused"

    code, body = _cli(w, repo, "status")
    assert code == 0 and set(body) == set(cc.STATUS_FIELDS)
    assert body["connection_state"] == "paused" and body["blocked"] is True

    code, body = _cli(w, repo, "resume", "--apply")
    assert (code, body["to_state"], body["policy_epoch"]) == (0, "ready", 3)
    assert pub.publish(w, 3).outcome == "published"

    rows = _exec(
        w.admin(),
        "SELECT `event`, actor, channel, reason_sha256 FROM"
        " connector_lifecycle_events WHERE binding_id=%s ORDER BY id",
        (w.binding,),
    ).fetchall()
    digest = hashlib.sha256(b"synthetic drill: rollback step 1").hexdigest()
    assert rows == (
        ("pause", "owner", "operator_cli", digest),
        ("resume", "owner", "operator_cli", None),
    )


def test_disconnect_locks_secret_ref_and_fences_publication(world: World, tmp_path):
    w = world
    _apply_channel(w)
    repo = control_for(w).repo
    pub = Snap()
    reason = tmp_path / "reason.txt"
    reason.write_text("synthetic drill: disconnect\r\n", encoding="utf-8")
    before = _state(w)
    code, body = _cli(w, repo, "disconnect", "--confirm", "disconnect", "--apply")
    assert (code, body) == (2, {"refused": "reason_required"})
    code, body = _cli(
        w, repo, "disconnect", "--reason-file", str(reason), "--apply"
    )  # no confirmation word
    assert code == 2
    assert _state(w) == before
    code, body = _cli(
        w,
        repo,
        "disconnect",
        "--confirm",
        "disconnect",
        "--reason-file",
        str(reason),
        "--apply",
    )
    assert code == 0
    assert body["upstream_revoked"] is False and body["vendor_data_erased"] is False
    binding, _, _, consents = _state(w)
    assert binding[0] == "disconnected"
    assert binding[1] == f"{cc.LOCKED_SECRET_PREFIX}synthetic-key-ref"
    assert binding[2] is not None
    assert consents == (0,)
    assert refused(lambda: pub.publish(w, body["policy_epoch"])) == (
        "connector_disconnected"
    )
    assert "synthetic-key-ref" not in json.dumps(body)
    (row,) = _exec(
        w.admin(),
        "SELECT reason_sha256 FROM connector_lifecycle_events"
        " WHERE binding_id=%s AND `event`='disconnect'",
        (w.binding,),
    ).fetchall()
    # CRLF normalised to LF before stripping: same hash as the LF text
    assert row == (hashlib.sha256(b"synthetic drill: disconnect").hexdigest(),)


def test_wrong_owner_is_refused_and_nothing_written(world: World):
    w = world
    _apply_channel(w)
    repo = control_for(w).repo
    before = _state(w)
    for action in ("pause", "disconnect", "status"):
        code, body = _cli(w, repo, action, "--apply", owner=OTHER)
        assert (code, body) == (2, {"refused": "owner_mismatch"})
    assert _state(w) == before


def test_apply_without_the_migration_fails_closed(world: World):
    w = world
    wizard = control_for(w)  # the route's control plane (channel NULL)
    repo = wizard.repo
    before = _state(w)
    code, body = _cli(w, repo, "pause")  # the dry run predicts the failure
    assert code == 2 and body["dry_run"] is True
    assert body["migration_missing"] == "apply migrate_lifecycle_channel"
    assert _state(w) == before
    code, body = _cli(w, repo, "pause", "--apply")
    assert code == 1
    assert body["errno"] == 1054 and body["hint"] == "apply migrate_lifecycle_channel"
    assert _state(w) == before  # rolled back: no epoch, no state change
    # the wizard path (channel NULL) still works without the migration
    wizard.pause(w.owner, "snaptrade")
    assert _state(w)[0][0] == "paused"

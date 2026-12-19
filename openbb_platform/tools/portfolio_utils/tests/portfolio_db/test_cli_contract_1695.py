"""Operator CLI wire contract (#1695): connector_cli and erasure_ledger.

Every PDP CLI prints exactly one JSON object; a refusal is
``{"refused": <code>}`` (exit 2) and a failure ``{"error": <code>}`` (exit 1),
and instants are RFC 3339 UTC with ``Z``. ``erasure_ledger`` printed plain
text before. Synthetic in-memory data only; no database is touched.
"""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db import (
    connector_cli as cli,
    connector_control as cc,
    erasure_ledger as el,
    wire_contract as wc,
)

from .test_erasure import OWNER, confirm, world

ENV = {cli.OWNER_ID_ENV: OWNER}
RETRIEVED = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
PUBLISHED = datetime(2026, 12, 16, 11, 30, 0, 250000, tzinfo=timezone.utc)


class Queue(cc.InMemoryJobQueue):
    def last_success(self, owner_id, provider):
        del owner_id, provider
        return RETRIEVED, PUBLISHED


def _one_json(run) -> tuple[int, dict]:
    lines: list[str] = []
    code = run(lines.append)
    assert len(lines) == 1, lines
    return code, json.loads(lines[0])


def test_connector_cli_status_instants_and_names(monkeypatch):
    monkeypatch.setattr(cli, "InMemoryJobQueue", Queue)
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "ready"))
    code, body = _one_json(
        lambda out: cli.main(
            ["status", "--owner", OWNER], repo=repo, environ=ENV, out=out
        )
    )
    assert code == 0
    assert body[wc.LAST_RETRIEVAL] == "2026-12-16T10:00:00Z"
    assert body[wc.LAST_PUBLICATION] == "2026-12-16T11:30:00.250000Z"
    for key in (wc.LAST_RETRIEVAL, wc.LAST_PUBLICATION):
        assert wc.INSTANT_RE.match(body[key])


def test_control_job_status_instant_is_z():
    repo = cc.InMemoryControlRepository()
    control = cc.ConnectorControl(repo, Queue())
    job = cc.JobRequest(
        job_id="job-1",
        owner_id=OWNER,
        binding_id="bind-1",
        provider="snaptrade",
        consent_policy_id="c-1",
        policy_epoch=1,
        requested_by="owner",
        resources=("positions",),
        queued_at=RETRIEVED,
    )
    control.queue.enqueue(job)
    assert control.job_status(OWNER, "job-1")["queued_at"] == "2026-12-16T10:00:00Z"


def _ledger(argv, repo=None, store=None) -> tuple[int, dict]:
    return _one_json(
        lambda out: el.main(
            argv,
            repo=repo,
            store=store,
            out=out,
            environ={"IMPORT_WIZARD_OWNER_ID": OWNER},
        )
    )


def test_erasure_ledger_create_and_refusal_are_json(tmp_path, monkeypatch):
    monkeypatch.setenv(el.LEDGER_ENV, str(tmp_path / "new.ledger"))
    assert _ledger(["--create"]) == (0, {"action": "create", "tombstones": 0})
    assert _ledger(["--create"]) == (2, {"refused": "ledger_exists"})
    assert _ledger(["--owner", "not-a-uuid"]) == (2, {"refused": "invalid_owner"})
    assert _ledger(["--apply"]) == (2, {"refused": "apply_needs_reapply_or_anchor"})


def test_erasure_ledger_status_and_reapply_are_json(tmp_path, monkeypatch):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    store.fail = True
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    store.fail = False
    assert _ledger(["--owner", OWNER], repo, store) == (
        0,
        {"action": "status", "tombstones": 1, "pending": 1, "fence": "closed"},
    )
    assert _ledger(["--owner", OWNER, "--reapply"], repo, store) == (
        0,
        {"action": "reapply", "dry_run": True, "pending": 1},
    )
    code, body = _ledger(["--owner", OWNER, "--reapply", "--apply"], repo, store)
    assert code == 0
    assert body == {
        "action": "reapply",
        "dry_run": False,
        "reapplied": 1,
        "erased_rows": 6,
    }


@pytest.mark.parametrize("argv", [["--owner", OWNER]])
def test_erasure_ledger_failure_is_an_error_code(tmp_path, monkeypatch, argv):
    _, _, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))

    class Broken:
        def ledger_anchor(self, owner_id):
            raise RuntimeError("synthetic outage")

    code, body = _ledger(argv, Broken(), store)
    assert code == 1 and body == {"error": "RuntimeError"}

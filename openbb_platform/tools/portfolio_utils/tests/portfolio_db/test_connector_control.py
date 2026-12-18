"""Connector control plane core (FS-017 #1558): consent gate, epochs, enqueue."""

# ruff: noqa: D103

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import connector_control as cc

OWNER = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def seeded(owner: str = OWNER, state: str = "consent_required"):
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding("bind-1", owner, "snaptrade", state))
    return repo


def consent(owner: str = OWNER, **kw) -> cc.ConsentRecord:
    base = {
        "id": "consent-1",
        "owner_id": owner,
        "provider": "snaptrade",
        "policy_version": "v1",
        "approved_resources": ("accounts", "positions"),
        "approved_at": NOW - timedelta(days=1),
    }
    base.update(kw)
    return cc.ConsentRecord(**base)


def control(repo, queue=None) -> cc.ConnectorControl:
    return cc.ConnectorControl(repo, queue or cc.InMemoryJobQueue(), clock=lambda: NOW)


# -- AT-01: no consent / expired / wrong owner -> nothing enqueued -------------


def test_no_consent_blocks_enqueue_and_status_is_readable() -> None:
    queue = cc.InMemoryJobQueue()
    ctl = control(seeded(), queue)
    with pytest.raises(cc.SyncBlocked) as err:
        ctl.request_sync(OWNER, "snaptrade", ("positions",))
    assert err.value.reason == "consent_required"
    assert queue.requests == []
    status = ctl.status(OWNER, "snaptrade")
    assert status["blocked"] is True
    assert status["blocked_reason"] == "consent_required"


def test_no_binding_blocks_as_unconfigured() -> None:
    ctl = control(cc.InMemoryControlRepository())
    assert ctl.gate(OWNER, "snaptrade").reason == "unconfigured"
    assert ctl.status(OWNER, "snaptrade")["configured"] is False


def test_expired_consent_blocks() -> None:
    repo = seeded()
    old = NOW - cc.CONSENT_MAX_AGE - timedelta(seconds=1)
    repo.record_consent(consent(approved_at=old))
    queue = cc.InMemoryJobQueue()
    with pytest.raises(cc.SyncBlocked) as err:
        control(repo, queue).request_sync(OWNER, "snaptrade", ("positions",))
    assert err.value.reason == "consent_expired"
    assert queue.requests == []


def test_consent_just_inside_max_age_is_valid() -> None:
    repo = seeded()
    repo.record_consent(consent(approved_at=NOW - cc.CONSENT_MAX_AGE))
    assert control(repo).gate(OWNER, "snaptrade").allowed


def test_revoked_consent_blocks() -> None:
    repo = seeded()
    ctl = control(repo)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    ctl.revoke_consent(OWNER, "snaptrade")
    assert ctl.gate(OWNER, "snaptrade").reason == "consent_required"


def test_consent_of_another_owner_does_not_authorize() -> None:
    repo = seeded(owner=OWNER)
    repo.add_binding(cc.Binding("bind-2", OTHER, "snaptrade", "consent_required"))
    repo.record_consent(consent(owner=OTHER))
    queue = cc.InMemoryJobQueue()
    with pytest.raises(cc.SyncBlocked):
        control(repo, queue).request_sync(OWNER, "snaptrade", ("positions",))
    assert queue.requests == []


def test_gate_rejects_mismatched_owner_rows_defensively() -> None:
    class Leaky(cc.InMemoryControlRepository):
        def active_consent(self, owner_id, provider):
            return consent(owner=OTHER)

    repo = Leaky()
    repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "ready"))
    assert control(repo).gate(OWNER, "snaptrade").reason == "wrong_owner"


def test_paused_binding_blocks_even_with_consent() -> None:
    repo = seeded()
    ctl = control(repo)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    assert ctl.gate(OWNER, "snaptrade").allowed
    ctl.pause(OWNER, "snaptrade")
    assert ctl.gate(OWNER, "snaptrade").reason == "paused"
    ctl.resume(OWNER, "snaptrade")
    assert ctl.gate(OWNER, "snaptrade").allowed


def test_disconnected_binding_blocks() -> None:
    repo = seeded(state="disconnected")
    repo.record_consent(consent())
    assert control(repo).gate(OWNER, "snaptrade").reason == "disconnected"


def test_resource_not_in_consent_is_refused() -> None:
    repo = seeded()
    repo.record_consent(consent(approved_resources=("accounts",)))
    with pytest.raises(cc.SyncBlocked) as err:
        control(repo).request_sync(OWNER, "snaptrade", ("positions",))
    assert err.value.reason == "resource_not_approved"


@pytest.mark.parametrize("resource", ["orders", "recent_orders", "trade", "lots"])
def test_unsupported_or_billable_resources_cannot_be_approved(resource) -> None:
    ctl = control(seeded())
    with pytest.raises(cc.ControlError):
        ctl.approve_consent(OWNER, "snaptrade", "v1", (resource,))


def test_unknown_provider_is_refused() -> None:
    with pytest.raises(cc.ControlError):
        control(seeded()).approve_consent(OWNER, "plaid", "v1", ("positions",))


@pytest.mark.parametrize(
    ("version", "gate", "message"),
    [
        ("v1\n", None, "invalid policy version"),
        ("v1", "gate-1\n", "invalid gate reference"),
    ],
)
def test_trailing_newline_is_refused(version, gate, message) -> None:
    """#1726: ``$`` matched before a final newline; the check must be whole-string."""
    ctl = control(seeded())
    with pytest.raises(cc.ControlError, match=message):
        ctl.approve_consent(OWNER, "snaptrade", version, ("positions",), gate)


def test_plain_version_and_gate_are_accepted() -> None:
    ctl = control(seeded())
    ctl.approve_consent(OWNER, "snaptrade", "v1.2_a-b", ("positions",), "gate-1")


# -- enqueue only --------------------------------------------------------------


def test_enqueue_records_request_with_consent_and_epoch() -> None:
    repo = seeded()
    queue = cc.InMemoryJobQueue()
    ctl = control(repo, queue)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("accounts", "positions"))
    job = ctl.request_sync(OWNER, "snaptrade", ("positions",))
    assert job.state == "queued"
    [req] = queue.requests
    assert req.binding_id == "bind-1"
    assert req.requested_by == "owner"
    assert req.resources == ("positions",)
    assert req.policy_epoch == cc.read_policy_epoch(repo, OWNER) == 1
    assert req.consent_policy_id == repo.active_consent(OWNER, "snaptrade").id
    assert queue.get(OWNER, job.job_id).state == "queued"
    assert queue.get(OTHER, job.job_id) is None


def test_empty_resources_refused() -> None:
    repo = seeded()
    ctl = control(repo)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    with pytest.raises(cc.ControlError):
        ctl.request_sync(OWNER, "snaptrade", ())


def test_control_module_has_no_network_or_adapter_imports() -> None:
    import ast  # noqa: PLC0415
    import inspect  # noqa: PLC0415

    tree = ast.parse(inspect.getsource(cc))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    banned = ("snaptrade_client", "requests", "httpx", "urllib", "socket")
    assert not any(n.startswith(banned) for n in names), names
    assert not any("portfolio_utils.snaptrade" in n for n in names)


# -- policy epoch --------------------------------------------------------------


def test_each_pause_and_approval_change_increments_epoch() -> None:
    repo = seeded()
    ctl = control(repo)
    assert cc.read_policy_epoch(repo, OWNER) == 0
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    assert cc.read_policy_epoch(repo, OWNER) == 1
    ctl.pause(OWNER, "snaptrade")
    assert cc.read_policy_epoch(repo, OWNER) == 2
    ctl.resume(OWNER, "snaptrade")
    assert cc.read_policy_epoch(repo, OWNER) == 3
    ctl.revoke_consent(OWNER, "snaptrade")
    assert cc.read_policy_epoch(repo, OWNER) == 4
    reasons = [e[2] for e in repo.epochs]
    assert reasons == ["consent_approved", "paused", "resumed", "consent_revoked"]
    events = [e.event for e in repo.lifecycle]
    assert events == ["pause", "resume", "revoke"]


def test_epoch_is_per_owner() -> None:
    repo = seeded()
    repo.add_binding(cc.Binding("bind-2", OTHER, "snaptrade", "consent_required"))
    control(repo).approve_consent(OTHER, "snaptrade", "v1", ("positions",))
    assert cc.read_policy_epoch(repo, OWNER) == 0
    assert cc.read_policy_epoch(repo, OTHER) == 1


def test_epoch_is_current_detects_a_change_after_enqueue() -> None:
    repo = seeded()
    ctl = control(repo)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    job_epoch = ctl.request_sync(OWNER, "snaptrade", ("positions",)).policy_epoch
    assert cc.epoch_is_current(repo, OWNER, job_epoch)
    ctl.pause(OWNER, "snaptrade")
    assert not cc.epoch_is_current(repo, OWNER, job_epoch)


def test_pause_without_binding_is_refused_and_epoch_unchanged() -> None:
    repo = cc.InMemoryControlRepository()
    with pytest.raises(cc.ControlError):
        control(repo).pause(OWNER, "snaptrade")
    assert cc.read_policy_epoch(repo, OWNER) == 0


# -- D5 status allowlist ---------------------------------------------------------


def test_status_keys_are_the_operational_allowlist_only() -> None:
    repo = seeded()
    ctl = control(repo)
    ctl.approve_consent(OWNER, "snaptrade", "v1", ("positions",))
    ctl.request_sync(OWNER, "snaptrade", ("positions",))
    status = ctl.status(OWNER, "snaptrade")
    assert set(status) == cc.STATUS_FIELDS
    assert status["provider"] == "snaptrade"
    assert status["read_only_mode"] is True
    assert status["queued_jobs"] == 1
    assert status["policy_epoch"] == 1
    assert OWNER not in repr(status)
    assert "bind-1" not in repr(status)


# -- the job carries the epoch its consent was verified under -------------------


def _revoke(repo, at=NOW) -> None:
    repo.commit_change(
        cc.PolicyChange(
            OWNER, "snaptrade", "consent_revoked", at, revoke_active_consent=True
        )
    )


def test_revoke_committing_after_the_consent_read_stales_the_job() -> None:
    """A revoke landing between the consent check and the epoch stamp."""

    class RevokeAfterConsentRead(cc.InMemoryControlRepository):
        fired = False

        def active_consent(self, owner_id, provider):
            found = super().active_consent(owner_id, provider)
            if not self.fired:
                self.fired = True
                _revoke(self)  # interleaved control change
            return found

    repo = RevokeAfterConsentRead()
    repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "ready"))
    repo.record_consent(consent())
    job = control(repo).request_sync(OWNER, "snaptrade", ("positions",))
    assert repo.fired
    assert job.policy_epoch == 0
    assert not cc.epoch_is_current(repo, OWNER, job.policy_epoch)


def test_concurrent_revoke_waits_for_the_snapshot() -> None:
    """Another thread's revoke cannot commit inside the gate's snapshot."""
    import threading  # pylint: disable=import-outside-toplevel

    class Racy(cc.InMemoryControlRepository):
        worker: threading.Thread | None = None

        def active_consent(self, owner_id, provider):
            found = super().active_consent(owner_id, provider)
            if self.worker is None:
                self.worker = threading.Thread(target=_revoke, args=(self,))
                self.worker.start()
                self.worker.join(timeout=0.5)  # commits now unless blocked
            return found

    repo = Racy()
    repo.add_binding(cc.Binding("bind-1", OWNER, "snaptrade", "ready"))
    repo.record_consent(consent())
    job = control(repo).request_sync(OWNER, "snaptrade", ("positions",))
    repo.worker.join(timeout=5)
    assert cc.read_policy_epoch(repo, OWNER) == 1
    assert job.policy_epoch == 0
    assert not cc.epoch_is_current(repo, OWNER, job.policy_epoch)


def test_snapshot_is_read_in_one_call() -> None:
    repo = seeded(state="ready")
    repo.record_consent(consent())
    snap = repo.gate_snapshot(OWNER, "snaptrade")
    assert snap.epoch == 0
    assert snap.binding.id == "bind-1" and snap.consent.id == "consent-1"

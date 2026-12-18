"""Pause, local disconnect and reconnect lifecycle (FS-038 #1579), in memory.

PRD 15.5 items 1-3, US-06, FR-042..FR-044, AT-21..AT-23. Synthetic data only.
"""

# ruff: noqa: D101, D102, D103, S106

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    connector_continuity as ccont,
    connector_control as cc,
)
from portfolio_utils.portfolio_db.mapping import (
    CanonicalAccount,
    DecisionRequest,
    DiscoveredAccount,
    InMemoryMappingRepository,
    MappingEngine,
)

OWNER = "00000000-0000-4000-8000-00000000000a"
BIND = "bind-1"
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
SECRET_CANARY = "SECRET-CANARY-should-never-appear"  # noqa: S105  # nosec B105


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def world(state: str = "ready", consent: bool = True):
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", state), "snaptrade-key-1")
    if consent:
        repo.record_consent(
            cc.ConsentRecord(
                "c-1", OWNER, "snaptrade", "v1", ("accounts", "positions"), T0
            )
        )
    queue = cc.InMemoryJobQueue()
    return cc.ConnectorControl(repo, queue, clock=Clock()), repo, queue


# -- pause / resume ----------------------------------------------------------


def test_pause_blocks_enqueue_keeps_data_and_resume_restores() -> None:
    control, repo, queue = world()
    job = control.request_sync(OWNER, "snaptrade", ["positions"])
    epoch = control.pause(OWNER, "snaptrade")
    assert epoch > job.policy_epoch
    assert repo.binding(OWNER, "snaptrade").state == "paused"
    assert repo.secret_ref(BIND) == "snaptrade-key-1"  # pause keeps the binding
    assert repo.active_consent(OWNER, "snaptrade") is not None  # and the consent
    assert queue.requests == [job]  # nothing is deleted
    with pytest.raises(cc.SyncBlocked):
        control.request_sync(OWNER, "snaptrade", ["positions"])
    control.resume(OWNER, "snaptrade")
    assert repo.binding(OWNER, "snaptrade").state == "ready"
    assert control.request_sync(OWNER, "snaptrade", ["positions"]).policy_epoch > epoch


# -- local disconnect --------------------------------------------------------


def test_disconnect_requires_explicit_confirmation() -> None:
    control, repo, _ = world()
    for bad in (None, "", "yes", "DISCONNECT", "vendor_erase"):
        with pytest.raises(cc.ControlError):
            control.disconnect(OWNER, "snaptrade", confirm=bad)
    assert repo.binding(OWNER, "snaptrade").state == "ready"
    assert repo.epochs == []


def test_disconnect_revokes_local_use_bumps_epoch_and_locks_secret_ref() -> None:
    control, repo, queue = world()
    job = control.request_sync(OWNER, "snaptrade", ["positions"])
    epoch = control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    assert epoch == job.policy_epoch + 1
    binding = repo.binding(OWNER, "snaptrade")
    assert binding.state == "disconnected"
    assert repo.secret_ref(BIND) == f"{cc.LOCKED_SECRET_PREFIX}snaptrade-key-1"
    assert repo.disconnected_at[BIND] is not None
    assert repo.active_consent(OWNER, "snaptrade") is None  # local use revoked
    assert repo.lifecycle[-1].event == "disconnect"
    assert repo.lifecycle[-1].outcome_class == "local_disconnect"
    # history kept: queued request and consent rows are not deleted
    assert queue.requests == [job]
    assert len(repo.consents) == 1
    with pytest.raises(cc.SyncBlocked) as blocked:
        control.request_sync(OWNER, "snaptrade", ["positions"])
    assert blocked.value.reason == "disconnected"
    status = control.status(OWNER, "snaptrade")
    assert status["connection_state"] == "disconnected"
    assert set(status) == cc.STATUS_FIELDS


def test_disconnect_works_from_paused_and_is_not_repeatable() -> None:
    control, repo, _ = world()
    control.pause(OWNER, "snaptrade")
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"
    with pytest.raises(cc.ControlError) as again:
        control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    assert again.value.kind == "conflict"


def test_disconnect_never_calls_anything_upstream(monkeypatch) -> None:
    """No adapter, transport or network import is reachable from the control."""
    import socket

    def deny(*_a, **_k):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    control, _, _ = world()
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    import portfolio_utils.portfolio_db.connector_control as mod

    src = Path(mod.__file__).read_text(encoding="utf-8")
    for forbidden in ("snaptrade.client", "transport", "urllib", "requests"):
        assert f"import {forbidden}" not in src
        assert f"from {forbidden}" not in src


# -- reconnect ---------------------------------------------------------------


def test_reconnect_after_disconnect_needs_new_secret_ref_and_consent() -> None:
    control, repo, _ = world()
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    with pytest.raises(cc.ControlError):
        control.reconnect(OWNER, "snaptrade")  # the locked ref cannot be reused
    with pytest.raises(cc.ControlError) as no_consent:
        control.reconnect(OWNER, "snaptrade", secret_ref="snaptrade-key-2")
    assert no_consent.value.kind == "conflict"
    control.approve_consent(OWNER, "snaptrade", "v2", ["accounts", "positions"])
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"  # still fenced
    for bad in ("locked:x", "a b", "x" * 65, "../etc", ""):
        with pytest.raises(cc.ControlError):
            control.reconnect(OWNER, "snaptrade", secret_ref=bad)
    epoch = control.reconnect(OWNER, "snaptrade", secret_ref="snaptrade-key-2")
    assert repo.binding(OWNER, "snaptrade").state == "verifying"
    assert repo.secret_ref(BIND) == "snaptrade-key-2"
    assert repo.lifecycle[-1].event == "reconnect"
    assert repo.lifecycle[-1].outcome_class == "verifying"
    assert control.current_epoch(OWNER) == epoch


def test_reconnect_refused_from_ready_or_paused() -> None:
    # "verifying" is reconnectable since #1580 (recovery after an epoch change)
    for state in ("ready", "paused"):
        control, _, _ = world(state)
        with pytest.raises(cc.ControlError) as exc:
            control.reconnect(OWNER, "snaptrade", secret_ref="snaptrade-key-2")
        assert exc.value.kind == "conflict"


def test_complete_reconnect_only_from_verifying_and_matching_binding() -> None:
    ok = ccont.ContinuityResult(True, (), 1, 1, 0)
    control, _, _ = world("ready")
    with pytest.raises(cc.ControlError):
        control.complete_reconnect(OWNER, "snaptrade", BIND, ok, 0)
    control, _, _ = world("reconnect_required")
    epoch = control.reconnect(OWNER, "snaptrade")
    with pytest.raises(cc.ControlError):
        control.complete_reconnect(OWNER, "snaptrade", "other-binding", ok, epoch)


def test_complete_reconnect_continuous_goes_ready_mismatch_goes_review() -> None:
    control, repo, _ = world("reconnect_required")
    epoch = control.reconnect(OWNER, "snaptrade")
    bad = ccont.ContinuityResult(False, ("new_remote_account",), 2, 1, 1)
    control.complete_reconnect(OWNER, "snaptrade", BIND, bad, epoch)
    assert repo.binding(OWNER, "snaptrade").state == "mapping_required"
    assert repo.lifecycle[-1].outcome_class == "continuity_review"
    epoch = control.reconnect(OWNER, "snaptrade")  # owner re-verifies after review
    ok = ccont.ContinuityResult(True, (), 1, 1, 0)
    control.complete_reconnect(OWNER, "snaptrade", BIND, ok, epoch)
    assert repo.binding(OWNER, "snaptrade").state == "ready"
    assert repo.lifecycle[-1].outcome_class == "continuity_ok"


# -- UI text (FR-044, AT-23) -------------------------------------------------


def test_lifecycle_text_distinguishes_the_four_outcomes() -> None:
    text = cc.LIFECYCLE_TEXT
    assert set(text) == {"pause", "local_disconnect", "upstream_revoke", "vendor_erase"}
    titles = {v["title"] for v in text.values()}
    assert len(titles) == 4
    local = text["local_disconnect"]
    assert local["performed_here"] is True
    assert "does not revoke" in local["effect"].lower()
    assert "does not delete" in local["effect"].lower()
    for outside in ("upstream_revoke", "vendor_erase"):
        assert text[outside]["performed_here"] is False
    assert "fidelity" in text["upstream_revoke"]["effect"].lower()
    assert "snaptrade" in text["vendor_erase"]["effect"].lower()


# -- continuity (FR-043, AT-22) ----------------------------------------------


KEY = b"k" * 32


class Keys:
    def ref_hmac_key(self) -> bytes:
        return KEY


def disc(remote: str, conn: str = "auth-1", ref: str = "ref-1", binding=BIND):
    from portfolio_utils.portfolio_db.mapping import ref_digest

    return DiscoveredAccount(
        binding_id=binding,
        provider_account_id=remote,
        connection_id=conn,
        institution_name="Fidelity",
        masked_number="****0001",
        account_type="individual",
        category="investment",
        status="open",
        institution_ref=ref_digest("Fidelity", ref, key=Keys()),
    )


def mapped_engine():
    repo = InMemoryMappingRepository()
    engine = MappingEngine(repo)
    engine.register_existing_account(
        CanonicalAccount(
            id="acct-1",
            owner_id=OWNER,
            household_id="hh-1",
            account_kind="investment",
            institution="Fidelity",
            masked_label="Brokerage ...0001",
            base_currency="USD",
        )
    )
    first = disc("remote-1")
    engine.discover(OWNER, [first], now=T0)
    engine.decide(
        DecisionRequest(
            owner_id=OWNER,
            source_key=first.source_key,
            action="map_existing",
            decided_by="owner",
            target_account_id="acct-1",
        ),
        now=T0,
    )
    return engine, repo


def test_same_authorization_and_accounts_is_continuous() -> None:
    engine, _ = mapped_engine()
    res = ccont.verify_continuity(engine, OWNER, BIND, [disc("remote-1")], now=T0)
    assert res.continuous and res.reasons == ()


def test_new_remote_id_goes_to_review_and_creates_no_account() -> None:
    engine, repo = mapped_engine()
    accounts = engine.accounts(OWNER)
    links = engine.links(OWNER)
    res = ccont.verify_continuity(
        engine, OWNER, BIND, [disc("remote-2", conn="auth-2")], now=T0
    )
    assert not res.continuous
    assert {"authorization_changed", "included_account_missing"} <= set(res.reasons)
    assert "new_remote_account" in res.reasons
    assert engine.accounts(OWNER) == accounts  # never auto-created
    new_links = [lk for lk in engine.links(OWNER) if lk not in links]
    assert all(lk.link_state != "included" for lk in new_links)
    items = engine.open_review_items(OWNER)
    assert any(i.kind == "continuity" for i in items)
    del repo


def test_extra_remote_account_is_review_not_silent_scope_expansion() -> None:
    engine, _ = mapped_engine()
    res = ccont.verify_continuity(
        engine,
        OWNER,
        BIND,
        [disc("remote-1"), disc("remote-9", ref="ref-9")],
        now=T0,
    )
    assert not res.continuous
    assert "new_remote_account" in res.reasons
    assert res.new_review_items == 1


def test_changed_authorization_with_same_remote_ids_is_review() -> None:
    engine, _ = mapped_engine()
    res = ccont.verify_continuity(
        engine, OWNER, BIND, [disc("remote-1", conn="auth-2")], now=T0
    )
    assert res.reasons == ("authorization_changed",)


def test_no_prior_mapping_is_never_continuous() -> None:
    engine = MappingEngine(InMemoryMappingRepository())
    res = ccont.verify_continuity(engine, OWNER, BIND, [disc("remote-1")], now=T0)
    assert not res.continuous
    assert "no_prior_mapping" in res.reasons


def test_records_from_another_binding_are_refused() -> None:
    engine, _ = mapped_engine()
    with pytest.raises(ValueError, match="binding_mismatch"):
        ccont.verify_continuity(
            engine, OWNER, BIND, [disc("remote-1", binding="bind-2")], now=T0
        )


def test_finish_reconnect_drives_the_state_and_logs_no_ids(caplog) -> None:
    control, repo, _ = world("reconnect_required")
    epoch = control.reconnect(OWNER, "snaptrade")
    engine, _ = mapped_engine()
    caplog.set_level(logging.DEBUG)
    res = ccont.finish_reconnect(
        control,
        engine,
        OWNER,
        "snaptrade",
        [disc("remote-1")],
        reconnect_epoch=epoch,
        now=T0,
    )
    assert res.continuous
    assert repo.binding(OWNER, "snaptrade").state == "ready"
    text = caplog.text
    for secret in (OWNER, BIND, "remote-1", "auth-1", "snaptrade-key-1"):
        assert secret not in text


def test_complete_reconnect_cannot_overwrite_a_racing_disconnect(monkeypatch) -> None:
    """State is compare-and-set inside the commit: a disconnect that lands wins."""
    control, repo, _ = world("reconnect_required")
    epoch = control.reconnect(OWNER, "snaptrade")
    stale = repo.binding(OWNER, "snaptrade")  # verifying, read before the race
    after = control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    monkeypatch.setattr(repo, "binding", lambda *_a: stale)
    ok = ccont.ContinuityResult(True, (), 1, 1, 0)
    for attempt in (epoch, after):  # stale epoch, then a current one: both refused
        with pytest.raises(cc.ControlError) as exc:
            control.complete_reconnect(OWNER, "snaptrade", BIND, ok, attempt)
        assert exc.value.kind == "conflict"
    assert repo.bindings[(OWNER, "snaptrade")].state == "disconnected"


# -- review fixes: continuity bypass, key rotation, stale result, expiry ------


@pytest.mark.parametrize("state", ["verifying", "mapping_required"])
def test_pause_resume_cannot_skip_continuity(state) -> None:
    """FR-043: pause is refused while continuity is pending (use disconnect)."""
    control, repo, _ = world(state)
    with pytest.raises(cc.ControlError) as exc:
        control.pause(OWNER, "snaptrade")
    assert exc.value.kind == "conflict"
    assert repo.binding(OWNER, "snaptrade").state == state


@pytest.mark.parametrize("state", ["verifying", "mapping_required"])
def test_revoke_reapprove_cannot_skip_continuity(state) -> None:
    """Revoke keeps a pending-continuity state; re-approval never yields ready."""
    control, repo, _ = world(state)
    control.revoke_consent(OWNER, "snaptrade")
    assert repo.binding(OWNER, "snaptrade").state == state
    control.approve_consent(OWNER, "snaptrade", "v2", ["accounts", "positions"])
    assert repo.binding(OWNER, "snaptrade").state == state


def test_revoke_and_reapprove_from_ready_round_trips() -> None:
    control, repo, _ = world("ready")
    control.revoke_consent(OWNER, "snaptrade")
    assert repo.binding(OWNER, "snaptrade").state == "consent_required"
    control.approve_consent(OWNER, "snaptrade", "v2", ["positions"])
    assert repo.binding(OWNER, "snaptrade").state == "ready"


def test_reconnect_refuses_the_locked_secret_ref_and_accepts_a_new_one() -> None:
    control, repo, _ = world()
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    control.approve_consent(OWNER, "snaptrade", "v2", ["accounts", "positions"])
    with pytest.raises(cc.ControlError):
        control.reconnect(OWNER, "snaptrade", secret_ref="snaptrade-key-1")
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"
    control.reconnect(OWNER, "snaptrade", secret_ref="snaptrade-key-2")
    assert repo.secret_ref(BIND) == "snaptrade-key-2"


@pytest.mark.parametrize("variant", ["SNAPTRADE-KEY-1", "Snaptrade-Key-1"])
def test_reconnect_refuses_a_case_only_variant_of_the_locked_ref(variant) -> None:
    """#1630: the DB trigger compares case-insensitively; the app does too."""
    control, repo, _ = world()
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    control.approve_consent(OWNER, "snaptrade", "v2", ["accounts", "positions"])
    with pytest.raises(cc.ControlError) as exc:
        control.reconnect(OWNER, "snaptrade", secret_ref=variant)
    assert str(exc.value) == "a new secret reference is required"
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"


def test_stale_continuity_result_cannot_complete_a_newer_reconnect() -> None:
    control, repo, _ = world("reconnect_required")
    first = control.reconnect(OWNER, "snaptrade")
    bad = ccont.ContinuityResult(False, ("new_remote_account",), 2, 1, 1)
    control.complete_reconnect(OWNER, "snaptrade", BIND, bad, first)
    newer = control.reconnect(OWNER, "snaptrade")
    assert newer > first
    ok = ccont.ContinuityResult(True, (), 1, 1, 0)
    with pytest.raises(cc.ControlError) as exc:  # result of the first attempt
        control.complete_reconnect(OWNER, "snaptrade", BIND, ok, first)
    assert exc.value.kind == "conflict"
    assert repo.binding(OWNER, "snaptrade").state == "verifying"
    control.complete_reconnect(OWNER, "snaptrade", BIND, ok, newer)
    assert repo.binding(OWNER, "snaptrade").state == "ready"


@pytest.mark.parametrize(
    "bad", ["snaptrade-key-2\n", "snaptrade-key-2\r\n", "\nsnaptrade-key-2"]
)
def test_reconnect_refuses_a_secret_ref_with_a_line_break(bad) -> None:
    """#1710: ``$`` matched before a trailing newline; the pattern is a fullmatch."""
    control, repo, _ = world()
    control.disconnect(OWNER, "snaptrade", confirm="disconnect")
    control.approve_consent(OWNER, "snaptrade", "v2", ["accounts", "positions"])
    with pytest.raises(cc.ControlError) as exc:
        control.reconnect(OWNER, "snaptrade", secret_ref=bad)
    assert str(exc.value) == "invalid secret reference"
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"

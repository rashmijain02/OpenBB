"""Local erasure preview, confirmation, tombstones and restore fence (FS-039 #1580).

PRD 15.5 item 4, sec 21 recovery, FR-044, FR-046, FR-060, AT-20, AT-32. In
memory and synthetic only; the MySQL proof is ``test_erasure_live.py``.
"""

# ruff: noqa: D101, D102, D103, S105, S106

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import (
    connector_continuity as ccont,
    connector_control as cc,
    erasure as er,
    erasure_ledger as el,
)

OWNER = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
BIND = "11111111-1111-4111-8111-111111111111"
ACCT = "22222222-2222-4222-8222-222222222222"
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
KEY_NAME = "snaptrade-key-1"
LABEL = "Brokerage 123456789"  # more than 4 digits: must be masked


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def rows():
    mirror = [
        er.MemRow("source_payloads", OWNER, "snaptrade", BIND),
        er.MemRow("source_position_snapshots", OWNER, "snaptrade", BIND),
        er.MemRow("source_transactions", OWNER, "snaptrade", BIND),
        er.MemRow("source_transactions", OWNER, "snaptrade", "other-binding"),
    ]
    canonical = [
        er.MemRow("account_snapshots", OWNER, "snaptrade", account_id=ACCT),
        er.MemRow("position_snapshots", OWNER, "snaptrade", account_id=ACCT),
        er.MemRow("activity_revisions", OWNER, "snaptrade", account_id=ACCT),
        # same account, other sources: must survive (FR-046)
        er.MemRow("account_snapshots", OWNER, "csv_import", account_id=ACCT),
        er.MemRow("activity_revisions", OWNER, "csv_legacy", account_id=ACCT),
        er.MemRow("account_snapshots", OWNER, "manual", account_id=ACCT),
        # another owner's SnapTrade facts: never in scope
        er.MemRow("account_snapshots", OTHER, "snaptrade", account_id="x"),
    ]
    return mirror, canonical


def world(state: str = "disconnected", tmp_path=None):
    repo = cc.InMemoryControlRepository()
    ref = (
        f"{cc.LOCKED_SECRET_PREFIX}{KEY_NAME}" if state == "disconnected" else KEY_NAME
    )
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", state), ref)
    clock = Clock()
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue(), clock=clock)
    mirror, canonical = rows()
    store = er.InMemoryErasureStore(repo, mirror, canonical, {ACCT: LABEL})
    ledger = el.TombstoneLedger.create(tmp_path / "erasure.ledger")
    svc = er.ErasureService(control, store, ledger, clock=clock, token_key=b"k" * 32)
    return svc, repo, store, ledger, clock


def confirm(svc, preview, **kw):
    args = {
        "owner_id": OWNER,
        "provider": "snaptrade",
        "actor": "owner",
        "preview_sha256": preview["preview_sha256"],
        "confirm_token": preview["confirm_token"],
        "confirm": "erase",
    }
    args.update(kw)
    return svc.confirm(**args)


# -- preview ----------------------------------------------------------------------


def test_preview_lists_accounts_evidence_derived_backups_and_preserved(tmp_path):
    svc, *_ = world(tmp_path=tmp_path)
    out = svc.preview(OWNER, "snaptrade", "owner")
    body = out["preview"]
    assert [a["account_id"] for a in body["accounts"]] == [ACCT]
    assert "123456789" not in json.dumps(body)  # masked: all digits counted
    assert body["accounts"][0]["label"].endswith("6789")
    assert body["evidence"] == {
        "source_payloads": 1,
        "source_position_snapshots": 1,
        "source_transactions": 1,  # the other binding's row is not counted
    }
    assert body["derived"] == {
        "account_snapshots": 1,
        "activity_revisions": 1,
        "position_snapshots": 1,
    }
    assert body["preserved"]["counts"] == {
        "account_snapshots": 2,
        "activity_revisions": 1,
    }
    assert "Bank of America" in body["preserved"]["summary"]
    assert body["backups"]["rolling_days"] == 30
    assert "re-applied" in body["backups"]["policy"]
    assert "never requests" in body["upstream"]["vendor_erase"]
    assert out["preview_sha256"] == er.preview_digest(body)
    assert out["confirmation_word"] == "erase"


def test_preview_lists_unexpired_catalogued_backups(tmp_path):
    class Catalog:
        def entries(self, owner_id):
            assert owner_id == OWNER
            return (
                er.BackupEntry(
                    "bk-old", T0 - timedelta(days=40), T0 - timedelta(days=10)
                ),
                er.BackupEntry("bk-1", T0 - timedelta(days=2), T0 + timedelta(days=28)),
            )

    svc, *_ = world(tmp_path=tmp_path)
    svc.backups = Catalog()
    entries = svc.preview(OWNER, "snaptrade", "owner")["preview"]["backups"]["entries"]
    assert [e["backup_id"] for e in entries] == ["bk-1"]


@pytest.mark.parametrize("state", ["ready", "paused", "verifying", "consent_required"])
def test_preview_needs_a_local_disconnect_first(tmp_path, state):
    svc, *_ = world(state=state, tmp_path=tmp_path)
    with pytest.raises(er.ErasureRefused) as info:
        svc.preview(OWNER, "snaptrade", "owner")
    assert info.value.reason == "disconnect_first"


@pytest.mark.parametrize(
    "actor", ["agent", "mcp", "schedule", "maintenance", "system", "OWNER", ""]
)
def test_no_agent_or_maintenance_task_can_preview_or_confirm(tmp_path, actor):
    svc, _, store, ledger, _ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    with pytest.raises(er.ErasureRefused) as info:
        svc.preview(OWNER, "snaptrade", actor)
    assert info.value.reason == "actor_not_owner"
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview, actor=actor)
    assert info.value.reason == "actor_not_owner" and info.value.kind == "forbidden"
    assert len(store.mirror) == 4 and ledger.entries() == ()


# -- confirmation -----------------------------------------------------------------


def test_confirm_erases_only_snaptrade_data_and_records_tombstones(tmp_path, caplog):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    epoch = svc.control.current_epoch(OWNER)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.portfolio_db"):
        out = confirm(svc, preview)
    assert out["status"] == "erased"
    assert out["upstream_revoked"] is False and out["vendor_data_erased"] is False
    assert sum(out["erased"].values()) == 6
    # CSV / legacy / manual facts and the other binding's and owner's rows stay
    assert sorted((r.table, r.source_kind) for r in store.canonical) == [
        ("account_snapshots", "csv_import"),
        ("account_snapshots", "manual"),
        ("account_snapshots", "snaptrade"),  # OTHER owner
        ("activity_revisions", "csv_legacy"),
    ]
    assert [r.binding_id for r in store.mirror] == ["other-binding"]
    # tombstone in the ledger AND the DB, epoch bumped, audit event recorded
    (t,) = ledger.entries()
    assert repo.tombstones(OWNER, "snaptrade") == (t,)
    assert t.binding_id == BIND and t.preview_sha256 == preview["preview_sha256"]
    assert t.secret_ref_sha256 == el.secret_ref_digest(KEY_NAME)
    assert svc.control.current_epoch(OWNER) == epoch + 1
    assert repo.lifecycle[-1].event == "erase_request"
    assert repo.lifecycle[-1].actor == "owner"
    # logs carry counts and classes only
    text = caplog.text
    for leak in (LABEL, "123456789", KEY_NAME, ACCT, BIND):
        assert leak not in text


def test_confirm_is_single_use(tmp_path):
    svc, *_ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    confirm(svc, preview)
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview)
    assert info.value.reason == "already_erased"


@pytest.mark.parametrize("word", [None, "", "Erase", "disconnect", "yes"])
def test_confirm_needs_the_explicit_word(tmp_path, word):
    svc, _, store, ledger, _ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview, confirm=word)
    assert info.value.reason == "confirmation_required"
    assert ledger.entries() == () and len(store.canonical) == 7


def test_token_is_bound_to_the_preview_hash_owner_and_time(tmp_path):
    svc, _, store, ledger, clock = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    other = "0" * 64
    for kw, reason in (
        ({"preview_sha256": other}, "token_invalid"),  # token names another hash
        ({"confirm_token": preview["confirm_token"][:-1] + "0"}, "token_invalid"),
        ({"confirm_token": "v1.1.abc"}, "token_invalid"),
        ({"confirm_token": ""}, "token_invalid"),
        ({"owner_id": OTHER}, "token_invalid"),
    ):
        with pytest.raises(er.ErasureRefused) as info:
            confirm(svc, preview, **kw)
        assert info.value.reason == reason, kw
    clock.now = T0 + er.CONFIRM_TTL + timedelta(seconds=1)
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview)
    assert info.value.reason == "token_expired"
    assert ledger.entries() == () and len(store.mirror) == 4


def test_a_token_from_another_service_key_is_refused(tmp_path):
    svc, *_ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    svc._key = b"z" * 32  # e.g. a restarted process  # pylint: disable=protected-access
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview)
    assert info.value.reason == "token_invalid"


def test_scope_change_after_preview_needs_a_new_preview(tmp_path):
    svc, _, store, ledger, _ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    store.canonical.append(er.MemRow("balances", OWNER, "snaptrade", account_id=ACCT))
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview)
    assert info.value.reason == "preview_changed"
    assert ledger.entries() == ()


def test_epoch_change_after_preview_needs_a_new_preview(tmp_path):
    svc, repo, *_ = world(tmp_path=tmp_path)
    preview = svc.preview(OWNER, "snaptrade", "owner")
    repo.commit_change(cc.PolicyChange(OWNER, "snaptrade", "mapping_decision", T0))
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, preview)
    assert info.value.reason == "preview_changed"


def test_store_failure_reports_incomplete_and_keeps_the_fence_closed(tmp_path):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    store.fail = True
    out = confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    assert out["status"] == "incomplete" and out["erased"] == {}
    # the ledger already has it, the DB does not: jobs stay fenced
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", BIND) == (
        "restore_fence_closed"
    )
    store.fail = False
    report = el.reapply(ledger, repo, store, OWNER, "snaptrade", apply=True)
    assert report.reapplied == 1 and report.erased_rows == 6
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", "new-binding") is None


def test_retry_after_incomplete_is_refused_until_reapplied(tmp_path):
    """#1580 review (HIGH): a retried confirm must not mint a second tombstone.

    The DB keeps one tombstone per (owner, binding): a second confirm would
    commit t2, and t1 could never be inserted, so an id-matched fence would
    stay closed for good. Preview and confirm refuse ``erasure_pending``.
    """
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    store.fail = True
    first = svc.preview(OWNER, "snaptrade", "owner")
    assert confirm(svc, first)["status"] == "incomplete"
    store.fail = False
    with pytest.raises(er.ErasureRefused) as info:
        svc.preview(OWNER, "snaptrade", "owner")
    assert info.value.reason == "erasure_pending"
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, first)  # a retry with the old (still valid) token
    assert info.value.reason == "erasure_pending"
    assert len(ledger.entries()) == 1 and repo.erasures == []
    report = el.reapply(ledger, repo, store, OWNER, "snaptrade", apply=True)
    assert report.reapplied == 1
    assert [t.id for t in repo.erasures] == [ledger.entries()[0].id]
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", "new-binding") is None


def test_second_ledger_line_for_a_binding_is_satisfied_by_its_db_row(tmp_path):
    """Fence and reapply match by (owner, binding), never by tombstone id."""
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    assert confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))["status"] == "erased"
    t1 = ledger.entries()[0]
    ledger.append(cc.Tombstone(**{**t1.__dict__, "id": "t-duplicate"}))
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", "new-binding") is None
    assert el.reapply(ledger, repo, store, OWNER, "snaptrade").pending == 0


class _SharedEffectiveStore(er.InMemoryErasureStore):
    def scope(self, owner_id, provider, binding_id):
        s = super().scope(owner_id, provider, binding_id)
        derived = {**s.derived, "blocked_shared_activities": 1}
        return er.ErasureScope(s.accounts, s.evidence, derived, s.preserved)


def test_shared_effective_activity_is_refused_before_ledger_and_epoch(tmp_path):
    """#1580 review: nothing is recorded when the store would refuse anyway."""
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    svc.store = _SharedEffectiveStore(repo, store.mirror, store.canonical)
    out = svc.preview(OWNER, "snaptrade", "owner")
    assert out["preview"]["derived"]["blocked_shared_activities"] == 1
    epoch = svc.control.current_epoch(OWNER)
    with pytest.raises(er.ErasureRefused) as info:
        confirm(svc, out)
    assert info.value.reason == "shared_activity_effective"
    assert ledger.entries() == () and repo.erasures == []
    assert svc.control.current_epoch(OWNER) == epoch
    assert not [e for e in repo.lifecycle if e.event == "erase_request"]


# -- reconnect / resurrection -----------------------------------------------------


def test_erased_binding_can_never_reconnect(tmp_path):
    svc, repo, *_ = world(tmp_path=tmp_path)
    repo.record_consent(
        cc.ConsentRecord("c-1", OWNER, "snaptrade", "v1", ("positions",), T0)
    )
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    with pytest.raises(cc.ControlError) as info:
        svc.control.reconnect(OWNER, "snaptrade", "brand-new-key")
    assert "erased" in str(info.value)
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"


def test_worker_gate_refuses_erased_binding_and_erased_credential_name(tmp_path):
    svc, repo, _, ledger, _ = world(tmp_path=tmp_path)
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    gate = el.connector_refusal
    assert gate(ledger, repo, OWNER, "snaptrade", BIND, KEY_NAME) == "connector_erased"
    # a new binding id still naming the erased credential
    assert gate(ledger, repo, OWNER, "snaptrade", "b2", KEY_NAME) == "credential_erased"
    assert (
        gate(ledger, repo, OWNER, "snaptrade", "b2", f"locked:{KEY_NAME}")
        == "credential_erased"
    )
    assert gate(ledger, repo, OWNER, "snaptrade", "b2", "rotated-key-2") is None
    assert gate(None, repo, OWNER, "snaptrade", "b2", "k") == "ledger_unconfigured"


# -- backup restore ---------------------------------------------------------------


def test_restore_reapplies_tombstones_before_jobs_and_never_resurrects(tmp_path):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    erased_view = (list(store.mirror), list(store.canonical))
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    # simulate restoring a pre-erasure backup: DB tombstones gone, rows back,
    # binding back to ready with the original credential name and consent
    repo.erasures.clear()
    store.mirror, store.canonical = erased_view
    repo.bindings[(OWNER, "snaptrade")] = cc.Binding(BIND, OWNER, "snaptrade", "ready")
    repo.secret_refs[BIND] = KEY_NAME
    repo.record_consent(
        cc.ConsentRecord("c-9", OWNER, "snaptrade", "v9", ("positions",), T0)
    )
    # the gate sees the restored 'ready' binding but the fence is closed
    assert svc.control.gate(OWNER, "snaptrade").allowed
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", BIND, KEY_NAME) == (
        "restore_fence_closed"
    )
    dry = el.reapply(ledger, repo, store, OWNER, "snaptrade")
    assert (dry.pending, dry.reapplied) == (1, 0)
    assert len(store.mirror) == 4  # dry run changed nothing
    done = el.reapply(ledger, repo, store, OWNER, "snaptrade", apply=True)
    assert done.reapplied == 1
    # binding locked again, consent revoked, erased rows gone again
    assert repo.binding(OWNER, "snaptrade").state == "disconnected"
    assert repo.secret_ref(BIND) == f"locked:{KEY_NAME}"
    assert repo.active_consent(OWNER, "snaptrade") is None
    assert not svc.control.gate(OWNER, "snaptrade").allowed
    assert [r.binding_id for r in store.mirror] == ["other-binding"]
    assert {r.source_kind for r in store.canonical if r.owner_id == OWNER} == {
        "csv_import",
        "csv_legacy",
        "manual",
    }
    # fence open again, but the erased binding/credential stay refused
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", BIND, KEY_NAME) == (
        "connector_erased"
    )
    assert el.reapply(ledger, repo, store, OWNER, "snaptrade").pending == 0


# -- ledger integrity -------------------------------------------------------------


def _tomb(n: int) -> cc.Tombstone:
    return cc.Tombstone(
        id=f"t-{n}",
        owner_id=OWNER,
        provider="snaptrade",
        binding_id=f"b-{n}",
        secret_ref_sha256=el.secret_ref_digest(f"key-{n}"),
        preview_sha256="a" * 64,
        erased_at=T0,
    )


def test_ledger_appends_idempotently_and_survives_reopen(tmp_path):
    path = tmp_path / "l"
    ledger = el.TombstoneLedger.create(path)
    ledger.append(_tomb(1))
    ledger.append(_tomb(1))
    ledger.append(_tomb(2))
    assert [t.id for t in el.TombstoneLedger(path).entries()] == ["t-1", "t-2"]
    assert KEY_NAME not in path.read_text()
    with pytest.raises(FileExistsError):
        el.TombstoneLedger.create(path)  # never overwrites a ledger


@pytest.mark.parametrize(
    "damage",
    ["edit", "edit_last", "drop_last", "drop_middle", "reorder", "garbage", "header"],
)
def test_a_damaged_ledger_fails_closed(tmp_path, damage):
    path = tmp_path / "l"
    ledger = el.TombstoneLedger.create(path)
    for n in (1, 2, 3):
        ledger.append(_tomb(n))
    lines = path.read_text().splitlines()
    if damage == "edit":
        lines[2] = lines[2].replace("b-2", "b-9")
    elif damage == "edit_last":  # no later line: only its own hash catches it
        lines[3] = lines[3].replace("b-3", "b-9")
    elif damage == "drop_last":
        lines[3] = lines[3][:-5]
    elif damage == "drop_middle":
        del lines[2]
    elif damage == "reorder":
        lines[2], lines[3] = lines[3], lines[2]
    elif damage == "garbage":
        lines.append("{not json")
    else:
        lines[0] = lines[0].replace("1", "2")
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(el.LedgerError) as info:
        ledger.entries()
    assert info.value.code == "ledger_corrupt"
    repo = cc.InMemoryControlRepository()
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", "b") == (
        "ledger_corrupt"
    )


def test_missing_or_unconfigured_ledger_fails_closed(tmp_path):
    repo = cc.InMemoryControlRepository()
    gone = el.TombstoneLedger(tmp_path / "absent")
    assert el.connector_refusal(gone, repo, OWNER, "snaptrade", "b") == "ledger_missing"
    with pytest.raises(el.LedgerError) as info:
        el.ledger_from_env({})
    assert info.value.code == "ledger_unconfigured"
    with pytest.raises(el.LedgerError):
        el.ledger_from_env({el.LEDGER_ENV: "relative/path"})
    assert el.ledger_from_env({el.LEDGER_ENV: str(tmp_path / "x")}).path.name == "x"


# -- #1579 review: a reconnect stuck in verifying can be restarted ----------------


def test_reconnect_stuck_in_verifying_is_recovered_by_reconnecting_again():
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", "disconnected"), "locked:k1")
    repo.record_consent(
        cc.ConsentRecord("c-1", OWNER, "snaptrade", "v1", ("positions",), T0)
    )
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue(), clock=lambda: T0)
    stale = control.reconnect(OWNER, "snaptrade", "k2")
    control.approve_consent(OWNER, "snaptrade", "v2", ["positions"])  # epoch moves
    ok = ccont.ContinuityResult(True, (), 1, 1, 0)
    with pytest.raises(cc.ControlError):
        control.complete_reconnect(OWNER, "snaptrade", BIND, ok, stale)
    assert repo.binding(OWNER, "snaptrade").state == "verifying"  # stuck
    fresh = control.reconnect(OWNER, "snaptrade")  # recovery: restart verifying
    control.complete_reconnect(OWNER, "snaptrade", BIND, ok, fresh)
    assert repo.binding(OWNER, "snaptrade").state == "ready"


# -- operator CLI (#1580 review) --------------------------------------------------


OWNER_ENV = {"IMPORT_WIZARD_OWNER_ID": OWNER}


def _cli(argv, repo=None, store=None, environ=None):
    lines: list[str] = []
    code = el.main(
        argv,
        repo=repo,
        store=store,
        out=lines.append,
        environ=OWNER_ENV if environ is None else environ,
    )
    return code, [json.loads(line) for line in lines]  # #1695: JSON output


def test_cli_creates_the_ledger_once(tmp_path, monkeypatch):
    path = tmp_path / "new.ledger"
    monkeypatch.setenv(el.LEDGER_ENV, str(path))
    assert _cli(["--create"]) == (0, [{"action": "create", "tombstones": 0}])
    assert el.TombstoneLedger(path).entries() == ()
    assert _cli(["--create"]) == (2, [{"refused": "ledger_exists"}])
    monkeypatch.setenv(el.LEDGER_ENV, "relative.ledger")
    assert _cli(["--create"])[0] == 2


def test_cli_reapply_is_a_dry_run_unless_apply(tmp_path, monkeypatch):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    store.fail = True
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    store.fail = False
    code, lines = _cli(["--owner", OWNER], repo, store)
    assert code == 0 and lines[-1]["fence"] == "closed"
    code, lines = _cli(["--owner", OWNER, "--reapply"], repo, store)
    assert code == 0 and lines[-1] == {
        "action": "reapply",
        "dry_run": True,
        "pending": 1,
    }
    assert repo.erasures == [] and len(store.canonical) == 7  # nothing changed
    assert _cli(["--owner", OWNER, "--apply"], repo, store)[0] == 2
    code, lines = _cli(["--owner", OWNER, "--reapply", "--apply"], repo, store)
    assert code == 0 and lines[-1]["reapplied"] == 1
    assert lines[-1]["erased_rows"] == 6
    assert _cli(["--owner", OWNER], repo, store)[1][-1]["fence"] == "open"
    assert KEY_NAME not in json.dumps(lines) and OWNER not in json.dumps(lines)


def test_cli_refuses_bad_input_and_damaged_ledgers(tmp_path, monkeypatch):
    _, repo, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    assert _cli(["--owner", "nope"], repo, store) == (
        2,
        [{"refused": "invalid_owner"}],
    )
    ledger.path.write_text("{not json\n")
    assert _cli(["--owner", OWNER], repo, store) == (2, [{"refused": "ledger_corrupt"}])
    monkeypatch.delenv(el.LEDGER_ENV)
    assert _cli(["--owner", OWNER], repo, store) == (
        2,
        [{"refused": "ledger_unconfigured"}],
    )


# -- #1696: the operator CLI is bound to the configured owner ----------------------


@pytest.mark.parametrize(
    ("environ", "code"),
    [({}, "owner_unconfigured"), ({"IMPORT_WIZARD_OWNER_ID": OTHER}, "owner_mismatch")],
)
@pytest.mark.parametrize("extra", [[], ["--reapply", "--apply"], ["--anchor"]])
def test_cli_requires_the_owner_binding(tmp_path, monkeypatch, environ, code, extra):
    svc, repo, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    store.fail = True
    confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))
    store.fail = False
    before = len(store.canonical)
    assert _cli(["--owner", OWNER, *extra], repo, store, environ) == (
        2,
        [{"refused": code}],
    )
    assert repo.erasures == [] and len(store.canonical) == before


def test_cli_create_needs_no_owner(tmp_path, monkeypatch):
    monkeypatch.setenv(el.LEDGER_ENV, str(tmp_path / "new.ledger"))
    assert _cli(["--create"], environ={}) == (
        0,
        [{"action": "create", "tombstones": 0}],
    )


def test_cli_provider_has_fixed_choices(tmp_path, monkeypatch):
    _, repo, store, ledger, _ = world(tmp_path=tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    with pytest.raises(SystemExit) as info:
        _cli(["--owner", OWNER, "--provider", "bogus"], repo, store)
    assert info.value.code == 2

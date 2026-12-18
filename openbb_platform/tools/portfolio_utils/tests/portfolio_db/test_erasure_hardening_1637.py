"""#1637 erasure hardening, offline: the ledger tail anchor and the new guards.

The tombstone ledger's hash chain proves the file is internally consistent,
not that it is complete. #1637 anchors the tail (entry count + chain hash) in
the DB with every erasure; every fence then requires the file to extend the
anchor. Each tamper case below passed every fence before the anchor existed.
All data is synthetic.
"""

# pylint: disable=redefined-outer-name
# ruff: noqa: S101,D103

from __future__ import annotations

import copy
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    erasure as er,
    erasure_ledger as el,
    migrate_erasure as me,
    migrate_erasure_hardening as mh,
)
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    snapshots as sp,
)

from . import (
    test_activity_publisher as ta,
    test_snapshot_publisher as ts,
)
from .activity_fakes import FakeConn as ActivityConn
from .snapshot_fakes import FakeConn as SnapshotConn
from .test_erasure import BIND, OTHER, OWNER, confirm, world

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
TAMPER = [
    ("truncated", "ledger_truncated"),  # the tail lines removed
    ("rolled_back", "ledger_truncated"),  # an older copy (valid prefix) restored
    ("replaced", "ledger_replaced"),  # another valid ledger of the same length
    ("fresh", "ledger_truncated"),  # replaced by a freshly created empty ledger
]


def _tomb(tid: str, owner: str = OWNER, binding: str = "b-x") -> cc.Tombstone:
    return cc.Tombstone(
        id=tid,
        owner_id=owner,
        provider="snaptrade",
        binding_id=binding,
        secret_ref_sha256=el.secret_ref_digest(f"key-{tid}"),
        preview_sha256="c" * 64,
        erased_at=T0,
    )


def _tamper(path: Path, kind: str, older: Path) -> None:
    """Damage ``path`` so its chain stays valid but no longer extends the anchor."""
    if kind == "truncated":
        lines = path.read_text().splitlines()
        path.write_text(lines[0] + "\n")  # header only: every entry removed
    elif kind == "rolled_back":
        shutil.copyfile(older, path)
    elif kind == "replaced":
        path.unlink()
        forged = el.TombstoneLedger.create(path)
        forged.append(_tomb("forged-1", OTHER))
        forged.append(_tomb("forged-2", OTHER))
    else:
        path.unlink()
        el.TombstoneLedger.create(path)
    el.TombstoneLedger(path).entries()  # still a valid chain on its own


# -- anchor arithmetic --------------------------------------------------------------


def test_append_and_state_return_the_chain(tmp_path):
    ledger = el.TombstoneLedger.create(tmp_path / "l")
    genesis = ledger.chain()
    assert len(genesis) == 1
    chain = ledger.append(_tomb("t-1"))
    assert len(chain) == 2 and chain[0] == genesis[0]
    assert ledger.append(_tomb("t-1")) == chain  # idempotent: same chain back
    entries, again = ledger.state()
    assert [t.id for t in entries] == ["t-1"] and again == chain
    assert el.tail_anchor(chain) == cc.LedgerAnchor(1, chain[1])


def test_anchor_refusal_accepts_only_extensions(tmp_path):
    ledger = el.TombstoneLedger.create(tmp_path / "l")
    ledger.append(_tomb("t-1"))
    chain = ledger.append(_tomb("t-2"))
    assert el.anchor_refusal(chain, None) is None  # no erasure committed yet
    for n in range(3):  # the file may run ahead of the DB (crash, restore)
        assert el.anchor_refusal(chain, cc.LedgerAnchor(n, chain[n])) is None
    assert el.anchor_refusal(chain[:2], cc.LedgerAnchor(2, chain[2])) == (
        "ledger_truncated"
    )
    assert el.anchor_refusal(chain, cc.LedgerAnchor(1, "f" * 64)) == "ledger_replaced"
    assert el.anchor_refusal(chain, cc.LedgerAnchor(-1, chain[0])) == (
        "ledger_truncated"
    )


# -- every fence detects the three tamper cases --------------------------------------


def _erased_world(tmp_path):
    """One erasure committed: the anchor holds a 2-entry ledger (OTHER + OWNER)."""
    svc, repo, store, ledger, clock = world(tmp_path=tmp_path)
    ledger.append(_tomb("t-other", OTHER, "b-other"))
    older = tmp_path / "older-copy.ledger"
    shutil.copyfile(ledger.path, older)  # a backup of the file before the erasure
    assert confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))["status"] == "erased"
    chain = ledger.chain()
    assert repo.anchors[OWNER] == cc.LedgerAnchor(2, chain[2])
    return svc, repo, store, ledger, older


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_worker_gate_detects_a_tampered_ledger(tmp_path, kind, code):
    _, repo, _, ledger, older = _erased_world(tmp_path)
    gate = el.connector_refusal
    assert gate(ledger, repo, OWNER, "snaptrade", "new-binding", "new-key") is None
    _tamper(ledger.path, kind, older)
    assert gate(ledger, repo, OWNER, "snaptrade", "new-binding", "new-key") == code


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_erasure_refuses_to_append_to_a_tampered_ledger(tmp_path, kind, code):
    svc, repo, _, ledger, older = _erased_world(tmp_path)
    # a second (new, disconnected) binding of the same owner
    repo.add_binding(
        cc.Binding("b-2", OWNER, "snaptrade", "disconnected"), "locked:key-2"
    )
    _tamper(ledger.path, kind, older)
    before = ledger.path.read_text()
    with pytest.raises(er.ErasureRefused) as info:
        svc.preview(OWNER, "snaptrade", "owner")
    assert info.value.reason == code
    assert ledger.path.read_text() == before  # nothing appended, nothing anchored
    assert repo.anchors[OWNER].entry_count == 2


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_reapply_and_cli_refuse_a_tampered_ledger(tmp_path, monkeypatch, kind, code):
    _, repo, store, ledger, older = _erased_world(tmp_path)
    _tamper(ledger.path, kind, older)
    with pytest.raises(el.LedgerError) as info:
        el.reapply(ledger, repo, store, OWNER, "snaptrade", apply=True)
    assert info.value.code == code
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    lines: list[str] = []
    assert (
        el.main(
            ["--owner", OWNER],
            repo=repo,
            store=store,
            out=lines.append,
            environ={"IMPORT_WIZARD_OWNER_ID": OWNER},
        )
        == 2
    )
    assert lines == [json.dumps({"refused": code})]


def test_store_refuses_a_chain_that_does_not_extend_the_anchor(tmp_path):
    _, repo, store, ledger, _ = _erased_world(tmp_path)
    t = _tomb("t-late", OWNER, "b-late")
    with pytest.raises(er.ErasureRefused) as info:
        store.apply(t, ledger.chain()[:2])  # an older chain than the anchor
    assert info.value.reason == "ledger_truncated"
    chain = ledger.append(t)
    store.apply(t, chain)
    assert repo.anchors[OWNER] == cc.LedgerAnchor(3, chain[3])
    store.apply(t, chain[:4])  # replay with the same chain: anchor unchanged
    assert repo.anchors[OWNER] == cc.LedgerAnchor(3, chain[3])


def test_crash_between_ledger_and_db_keeps_the_restore_fence_semantics(tmp_path):
    """The file one entry ahead of the anchor is the expected crash state."""
    svc, repo, store, ledger, _ = _erased_world(tmp_path)
    repo.add_binding(
        cc.Binding("b-2", OWNER, "snaptrade", "disconnected"), "locked:key-2"
    )
    store.fail = True
    assert confirm(svc, svc.preview(OWNER, "snaptrade", "owner"))["status"] == (
        "incomplete"
    )
    assert repo.anchors[OWNER].entry_count == 2 and len(ledger.entries()) == 3
    gate = el.connector_refusal
    assert gate(ledger, repo, OWNER, "snaptrade", "b-3") == "restore_fence_closed"
    store.fail = False
    assert el.reapply(ledger, repo, store, OWNER, "snaptrade", apply=True).reapplied
    assert repo.anchors[OWNER].entry_count == 3
    assert gate(ledger, repo, OWNER, "snaptrade", "b-3") is None
    assert BIND in {t.binding_id for t in repo.erasures}


# -- the publishers' fence -------------------------------------------------------------


class _Snap:
    name = "snapshot"

    def conn(self):
        c = SnapshotConn()
        c.seed_epoch(ts.OWNER, 1)
        return c

    def publish(self, conn, c):
        return sp.publish_snapshot(conn, c, approval_ref=ts.approve(conn, c))

    def cand(self):
        return ts.cand()


class _Act:
    name = "activity"

    def conn(self):
        c = ActivityConn()
        c.seed_epoch(ta.OWNER, 1)
        return c

    def publish(self, conn, c):
        approvals = ta.approve(conn, c, outcome="accepted")
        return ap.publish_activities(conn, c, approvals=approvals)

    def cand(self):
        return ta.cand()


@pytest.fixture(params=[_Snap(), _Act()], ids=lambda p: p.name)
def pub(request):
    return request.param


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_publishers_detect_a_tampered_ledger(pub, tmp_path, kind, code):
    path = Path(os.environ[el.LEDGER_ENV])  # conftest: an empty ledger per test
    ledger = el.TombstoneLedger(path)
    ledger.append(_tomb("t-other", OTHER, "b-other"))
    older = tmp_path / "older.ledger"
    shutil.copyfile(path, older)
    chain = ledger.append(_tomb("t-1", ts.OWNER, "old-binding"))
    conn = pub.conn()
    conn.committed.tombstones = [("t-1", "old-binding")]
    conn.committed.ledger_anchor = (2, chain[2])
    assert pub.publish(conn, pub.cand()).outcome == "published"
    _tamper(path, kind, older)
    conn = pub.conn()
    conn.committed.tombstones = [("t-1", "old-binding")]
    conn.committed.ledger_anchor = (2, chain[2])
    with pytest.raises(sp.PublishRefused) as info:
        pub.publish(conn, pub.cand())
    assert info.value.code == code
    assert conn.commits == 0 and conn.log[-1] == "ROLLBACK"


def _published(pub):
    """Commit a SnapTrade candidate once and replay it once (ledger intact)."""
    ledger = el.TombstoneLedger(Path(os.environ[el.LEDGER_ENV]))
    conn, c = pub.conn(), pub.cand()
    assert pub.publish(conn, c).outcome == sp.OUTCOME_PUBLISHED
    assert pub.publish(conn, c).outcome == sp.OUTCOME_REPLAYED
    return conn, c, ledger


def _refused_replay(pub, conn, c) -> str:
    commits = conn.commits
    with pytest.raises(sp.PublishRefused) as info:
        pub.publish(conn, c)
    assert conn.commits == commits and conn.log[-1] == "ROLLBACK"
    return info.value.code


def test_replay_after_an_erasure_is_refused(pub):
    """#1637 review: the fence runs before the replay lookup, so a retry of a
    batch committed before the erasure is refused, not reported as success.
    """
    conn, c, ledger = _published(pub)
    chain = ledger.append(_tomb("t-1", ts.OWNER, "bind-1"))
    conn.committed.tombstones = [("t-1", "bind-1")]
    conn.committed.ledger_anchor = (1, chain[1])
    assert _refused_replay(pub, conn, c) == "connector_erased"


def test_replay_after_a_restore_is_refused(pub):
    conn, c, ledger = _published(pub)
    ledger.append(_tomb("t-1", ts.OWNER, "bind-1"))  # DB restored: no tombstone row
    assert _refused_replay(pub, conn, c) == "restore_fence_closed"


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_replay_against_a_tampered_ledger_is_refused(pub, tmp_path, kind, code):
    conn, c, ledger = _published(pub)
    ledger.append(_tomb("t-other", OTHER, "b-other"))
    older = tmp_path / "older.ledger"
    shutil.copyfile(ledger.path, older)
    chain = ledger.append(_tomb("t-2", OTHER, "b-other-2"))
    conn.committed.ledger_anchor = (2, chain[2])
    assert pub.publish(conn, c).outcome == sp.OUTCOME_REPLAYED  # intact: replay
    _tamper(ledger.path, kind, older)
    assert _refused_replay(pub, conn, c) == code


def test_replay_with_a_missing_ledger_is_refused(pub):
    conn, c, ledger = _published(pub)
    ledger.path.unlink()
    assert _refused_replay(pub, conn, c) == "ledger_missing"


def test_csv_replay_is_not_fenced(tmp_path):
    conn = _Snap().conn()
    c = ts.cand(source_kind="csv_import")
    assert sp.publish_snapshot(conn, c, approval_ref=ts.approve(conn, c)).outcome == (
        sp.OUTCOME_PUBLISHED
    )
    Path(os.environ[el.LEDGER_ENV]).unlink()  # no ledger at all
    again = sp.publish_snapshot(conn, c, approval_ref=ts.approve(conn, c))
    assert again.outcome == sp.OUTCOME_REPLAYED


def test_duplicate_key_replay_is_fenced_too_snapshot(monkeypatch):
    """A racing worker commits the same candidate, then the ledger vanishes:
    the duplicate-key replay path refuses instead of reporting success.
    """
    conn, c = _Snap().conn(), ts.cand()
    did = ts.approve(conn, c)
    other = SnapshotConn()
    real = sp._insert_receipt  # pylint: disable=protected-access
    fired: list[int] = []

    def racing(cur, *args, **kwargs):
        if not fired:
            fired.append(1)
            other.committed = conn.committed
            sp.publish_snapshot(other, c, approval_ref=did)
            conn.committed = other.committed
            conn.work.receipts.update(other.committed.receipts)
            Path(os.environ[el.LEDGER_ENV]).unlink()
        return real(cur, *args, **kwargs)

    monkeypatch.setattr(sp, "_insert_receipt", racing)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "ledger_missing"


def test_duplicate_key_replay_is_fenced_too_activity():
    conn, c = _Act().conn(), ta.cand()
    approvals = ta.approve(conn, c, outcome="accepted")
    other = ActivityConn()
    fired: list[int] = []

    def race() -> None:
        if fired:
            return
        fired.append(1)
        other.committed = conn.committed
        ap.publish_activities(other, c, approvals=approvals)
        conn.committed = other.committed
        conn.work.receipts.update(copy.deepcopy(other.committed.receipts))
        Path(os.environ[el.LEDGER_ENV]).unlink()

    conn.before[ap.SQL_INSERT_RECEIPT] = race
    with pytest.raises(sp.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "ledger_missing"


# -- anchor backfill (--anchor) ------------------------------------------------------------


def _pre_1637_world(tmp_path, monkeypatch):
    """Build an owner erased before #1637: tombstones in file and DB, no anchor."""
    _, repo, store, ledger, _ = _erased_world(tmp_path)
    del repo.anchors[OWNER]
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    return repo, store, ledger


def _cli(args, repo, store) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = el.main(
        ["--owner", OWNER, *args],
        repo=repo,
        store=store,
        out=lines.append,
        environ={"IMPORT_WIZARD_OWNER_ID": OWNER},
    )
    return code, [json.loads(line) for line in lines]  # #1695: JSON output


def test_anchor_backfill_is_a_dry_run_by_default(tmp_path, monkeypatch):
    repo, store, ledger = _pre_1637_world(tmp_path, monkeypatch)
    assert _cli(["--anchor"], repo, store) == (
        0,
        [{"action": "anchor", "dry_run": True, "entries": 2}],
    )
    assert OWNER not in repo.anchors
    assert _cli(["--anchor", "--apply"], repo, store) == (
        0,
        [{"action": "anchor", "dry_run": False, "entries": 2}],
    )
    chain = ledger.chain()
    assert repo.anchors[OWNER] == cc.LedgerAnchor(2, chain[2])
    # the fences now check the file for this owner
    assert el.connector_refusal(ledger, repo, OWNER, "snaptrade", "b-9") is None


def test_anchor_backfill_never_moves_an_existing_anchor(tmp_path, monkeypatch):
    repo, store, ledger = _pre_1637_world(tmp_path, monkeypatch)
    assert _cli(["--anchor", "--apply"], repo, store)[0] == 0
    before = repo.anchors[OWNER]
    ledger.append(_tomb("t-later", OTHER, "b-later"))  # the file grows
    assert _cli(["--anchor", "--apply"], repo, store) == (
        0,
        [{"action": "anchor", "anchor": "present_unchanged"}],
    )
    assert repo.anchors[OWNER] == before
    assert store.anchor(OWNER, ledger.chain()) is False  # the store refuses too
    assert repo.anchors[OWNER] == before


def test_anchor_backfill_refuses_a_ledger_missing_a_db_tombstone(tmp_path, monkeypatch):
    repo, store, ledger = _pre_1637_world(tmp_path, monkeypatch)
    ledger.path.unlink()
    forged = el.TombstoneLedger.create(ledger.path)
    forged.append(_tomb("forged-1", OTHER))
    for args in (["--anchor"], ["--anchor", "--apply"]):
        assert _cli(args, repo, store) == (2, [{"refused": "ledger_incomplete"}])
    assert OWNER not in repo.anchors


@pytest.mark.parametrize(("kind", "code"), TAMPER)
def test_anchor_backfill_refuses_a_tampered_ledger(tmp_path, monkeypatch, kind, code):
    _, repo, store, ledger, older = _erased_world(tmp_path)
    monkeypatch.setenv(el.LEDGER_ENV, str(ledger.path))
    _tamper(ledger.path, kind, older)
    assert _cli(["--anchor", "--apply"], repo, store) == (2, [{"refused": code}])
    assert repo.anchors[OWNER].entry_count == 2


def test_apply_needs_an_action(tmp_path, monkeypatch):
    repo, store, _ = _pre_1637_world(tmp_path, monkeypatch)
    assert _cli(["--apply"], repo, store) == (
        2,
        [{"refused": "apply_needs_reapply_or_anchor"}],
    )


# -- migration text ----------------------------------------------------------------------


def test_activity_guards_require_a_snaptrade_link():
    """The #1580 guards only checked that no *other* link was left."""
    for table in mh.REPLACED_GUARDS:
        old = me.DELETE_GUARDS[table]
        assert "l.source_kind = 'snaptrade'" not in old, table  # the #1637 gap
    new = mh.DELETE_GUARDS
    assert f"FROM {mh.MARKS} k WHERE k.activity_id = OLD.id" in new["activities"]
    for table in ("transfer_links", "privacy_classifications"):
        assert "l.source_kind = 'snaptrade'" in new[table], table
        assert "l.source_kind <> 'snaptrade'" in new[table], table
    marks = next(t for t in mh.TRIGGERS if t.name == f"trg_{mh.MARKS}_bi")
    assert "BEFORE INSERT" in marks.ddl
    assert "l.source_kind = 'snaptrade'" in marks.ddl
    assert "l.source_kind <> 'snaptrade'" in marks.ddl


def test_new_guards_exist_before_the_old_ones_are_dropped():
    names = [t.name for t in mh.MIGRATION.tables]
    for table in mh.REPLACED_GUARDS:
        assert names.index(mh.guard_name(table)) < names.index(
            f"drop trg_{table}_erase_bd"
        )
    drops = [t for t in mh.MIGRATION.tables if t.ddl.startswith("DROP")]
    assert all("IF EXISTS" in t.ddl and t.guard is None for t in drops)
    assert mh.MIGRATION.requires == ((me.MIGRATION_NAME, me.MIGRATION_VERSION),)


def test_marks_cascade_with_their_activity_and_anchor_only_moves_forward():
    marks, anchors = (t.ddl for t in mh.TABLES)
    assert "REFERENCES activities (owner_id, id) ON DELETE CASCADE" in marks
    assert f"UNIQUE KEY uq_{mh.ANCHORS}_owner (owner_id)" in anchors
    ddl = {t.name: t.ddl for t in mh.TRIGGERS}
    assert "NEW.entry_count < OLD.entry_count" in ddl[f"trg_{mh.ANCHORS}_bu"]
    assert "SIGNAL SQLSTATE" in ddl[f"trg_{mh.ANCHORS}_bd"]


def test_grants_are_column_scoped_and_never_delete_or_lock():
    text = mh.table_grants_sql()
    assert "DELETE" not in text and "LOCK TABLES" not in text
    assert "GRANT OPTION" not in text and "*.*" not in text
    assert re.search(r"ON \w+\.\* ", text) is None  # no schema-wide grant
    # FOR UPDATE on the anchor: SELECT plus a column UPDATE grant
    assert (
        f"GRANT SELECT (owner_id, entry_count, tail_sha256), INSERT, UPDATE "
        f"(entry_count, tail_sha256, anchored_at) ON {mh.DB}.{mh.ANCHORS} TO "
        f"'{mh.ROLE}';" in text
    )
    for role in me.READ_ROLES:
        assert (
            f"GRANT SELECT (owner_id, entry_count, tail_sha256) ON "
            f"{mh.DB}.{mh.ANCHORS} TO '{role}';" in text
        )


def test_every_trigger_read_is_granted_to_the_definer():
    cols = mh.MIGRATOR_GUARD_COLUMNS
    for t in mh.TRIGGERS:
        table = re.search(r" ON (\w+) FOR EACH ROW", t.ddl).group(1)
        for col in re.findall(r"(?:OLD|NEW)\.([a-z0-9_]+)", t.ddl):
            assert col in cols[table], (t.name, col)
        for alias_table, col in re.findall(
            r"FROM (\w+) \w+ WHERE \w+\.([a-z0-9_]+)", t.ddl
        ):
            assert col in cols[alias_table], (t.name, alias_table, col)


def test_dry_run_never_connects(capsys):
    def boom(_db):
        raise AssertionError("dry run connected")

    assert mh.run([], connect=boom) == 0
    out = capsys.readouterr().out
    assert f"CREATE TABLE IF NOT EXISTS {mh.ANCHORS}" in out
    assert "DROP TRIGGER IF EXISTS trg_activities_erase_bd;" in out

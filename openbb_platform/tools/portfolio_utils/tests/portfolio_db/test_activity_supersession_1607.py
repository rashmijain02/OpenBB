"""#1607: header corrections supersede the activity (owner decision G2), offline.

Drives the real publisher against the in-memory store (``activity_fakes``, which
mimics the #1607 table and v2 lifecycle trigger), the real decision persister
against ``decision_fakes``, and the migration module's text. The live behaviour
(InnoDB, grants, triggers, erasure cascade, as-known-at reads) is in
``test_activity_supersession_live_1607.py``. All data is synthetic.
"""

# ruff: noqa: D103, S101
# pylint: disable=redefined-outer-name

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date, timedelta

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_activity_lifecycle as mal,
    migrate_activity_supersession as mas,
)
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    decisions as dp,
)

from . import test_decision_persister as tdp
from .activity_fakes import FakeConn
from .decision_fakes import (
    FakeConn as DecisionConn,
    State,
    owner_row,
    policy,
)
from .test_activity_publisher import (
    ACCOUNT,
    INST,
    KEY_A,
    KEY_B,
    OWNER,
    T0,
    approve,
    cand,
    correction,
    publish,
    revisions,
    row,
    val,
)

INST2 = "0000000c-0000-4000-8000-000000000004"
MOVED = date(2026, 11, 27)


@pytest.fixture
def conn() -> FakeConn:
    c = FakeConn()
    c.seed_epoch(OWNER, 1)
    return c


def heads(conn: FakeConn, key: str = KEY_A) -> list[dict]:
    """Every activity linked under ``key`` (old and new), oldest first."""
    ids = {lk["activity_id"] for lk in conn.committed.links if lk["source_key"] == key}
    acts = [conn.committed.activities[i] for i in ids]
    return sorted(acts, key=lambda a: a["status"] != "superseded")


def moved(prev: ap.ActivityRevisionRow, **kw) -> ap.ActivityRevisionRow:
    kw.setdefault("trade_date", MOVED)
    return correction(prev, header_change=True, **kw)


def supersede(conn: FakeConn, r1=None, **kw):
    r1 = r1 or row()
    publish(conn, cand([r1]))
    r2 = moved(r1, **kw)
    c = cand([r2], source_ref="b2", valid_as_of=T0 + timedelta(days=1))
    return r1, r2, c, publish(conn, c)


# ---- identity and validation -------------------------------------------------


def test_header_change_ref_differs_from_a_plain_correction_with_same_content():
    r1 = row()
    plain = correction(r1, trade_date=MOVED)
    declared = replace(plain, header_change=True)
    c = cand()
    assert plain.content_sha256 == declared.content_sha256  # content unchanged
    assert c.revision_ref(plain) != c.revision_ref(declared)
    # refs of every other row keep their pre-#1607 value
    assert c.revision_ref(r1) == c.revision_ref(replace(r1, header_change=False))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"supersedes_content_sha256": None}, "invalid_header_change"),
        ({"lifecycle": "cancelled"}, "invalid_header_change"),
        ({"header_change": 1}, "invalid_row"),
    ],
)
def test_invalid_header_change_rows_are_refused_before_sql(change, code):
    r = replace(moved(row()), **change)
    with pytest.raises(ap.PublishRefused) as info:
        ap.validate_candidate(cand([r]))
    assert info.value.code == code


def test_undeclared_header_change_is_refused_and_writes_nothing(conn):
    r1 = row()
    publish(conn, cand([r1]))
    before = conn.counts()
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([correction(r1, trade_date=MOVED)], source_ref="b2"))
    assert info.value.code == "header_change_undeclared"
    assert conn.counts() == before


def test_declared_header_change_without_a_change_is_refused(conn):
    r1 = row()
    publish(conn, cand([r1]))
    same = correction(r1, amount=val("-1"), header_change=True)
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([same], source_ref="b2"))
    assert info.value.code == "header_change_mismatch"


def test_supersession_on_an_automatic_approval_is_refused(conn):
    r1 = row()
    publish(conn, cand([r1]))
    c = cand([moved(r1)], source_ref="b2")
    did = str(uuid.uuid4())
    conn.seed_decision(
        OWNER,
        did,
        c.revision_ref(c.rows[0]),
        1,
        outcome="accepted",
        decided_by="auto_policy",
    )
    before = conn.counts()
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals={KEY_A: did})
    assert info.value.code == "supersession_needs_owner"
    assert conn.counts() == before


# ---- the supersession ------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"trade_date": MOVED},
        {"trade_date": date(2026, 11, 30), "settle_date": date(2026, 12, 2)},
        {"trade_date": date(2026, 11, 30), "instrument_id": INST2},
        {"trade_date": date(2026, 11, 30), "activity_class": "sell"},
    ],
)
def test_header_correction_supersedes_in_one_transaction(conn, change):
    _r1, r2, _c, res = supersede(conn, **change)
    assert res.outcome == ap.OUTCOME_PUBLISHED
    assert res.counts == {
        "rows": 1,
        "created": 0,
        "corrected": 0,
        "cancelled": 0,
        "unchanged": 0,
        "superseded": 1,
    }
    assert conn.commits == 2
    old, new = heads(conn)
    # old: header untouched, retired by a publisher-written cancelled revision
    assert (old["trade_date"], old["instrument_id"]) == (date(2026, 11, 30), INST)
    assert old["status"] == ap.STATUS_SUPERSEDED
    old_revs = revisions(conn, old["id"])
    assert [r["revision_no"] for r in old_revs] == [1, 2]
    retiring = old_revs[1]
    assert old["effective_revision_id"] == retiring["id"]
    assert retiring["supersedes_revision_id"] == old_revs[0]["id"]
    assert conn.committed.lifecycles[retiring["id"]]["lifecycle"] == "cancelled"
    # the retiring revision copies the effective content (old header)
    assert retiring["amount"] == old_revs[0]["amount"]
    assert retiring["content_sha256"] != old_revs[0]["content_sha256"]
    # new: corrected header, revision 1, effective, same lineage key
    for k, v in change.items():
        assert new[k] == v
    new_revs = revisions(conn, new["id"])
    assert [r["revision_no"] for r in new_revs] == [1]
    assert new_revs[0]["supersedes_revision_id"] is None
    assert new_revs[0]["content_sha256"] == r2.content_sha256
    assert new["status"] == "effective"
    assert conn.committed.lifecycles[new_revs[0]["id"]]["lifecycle"] == "active"
    # the link, written by this generation
    (link,) = conn.committed.supersessions
    assert link == {
        "owner_id": OWNER,
        "old_activity_id": old["id"],
        "new_activity_id": new["id"],
        "retiring_revision_id": retiring["id"],
        "generation_id": res.generation_id,
    }
    assert {r["generation_id"] for r in (retiring, new_revs[0])} == {res.generation_id}
    # lineage and private_no_model for both new revisions and the new activity
    subjects = {(p["subject_table"], p["subject_ref"]) for p in conn.committed.privacy}
    assert {
        ("activities", new["id"]),
        ("activity_revisions", new_revs[0]["id"]),
        ("activity_revisions", retiring["id"]),
    } <= subjects
    refs = {x["canonical_ref"] for x in conn.committed.lineage}
    assert {new_revs[0]["id"], retiring["id"]} <= refs


def test_retiring_revision_hash_is_rebuildable_from_stored_values(conn):
    r1, r2, _c, _res = supersede(conn)
    old, _new = heads(conn)
    retiring = revisions(conn, old["id"])[1]
    # old header and values, the correction's valid_as_of, lifecycle cancelled
    expected = replace(
        r1,
        lifecycle="cancelled",
        valid_as_of=r2.valid_as_of,
        supersedes_content_sha256=None,
    ).content_sha256
    assert retiring["content_sha256"] == expected


def test_replay_is_exactly_once(conn):
    _r1, _r2, c, _res = supersede(conn)
    before = conn.counts()
    again = ap.publish_activities(
        conn, c, approvals={KEY_A: next(iter(conn.committed.links))["decision_id"]}
    )
    assert again.outcome == ap.OUTCOME_REPLAYED
    assert again.counts["superseded"] == 1
    assert conn.counts() == before


@pytest.mark.parametrize(
    "stage", ("revision", "link", "status", *ap.SUPERSESSION_FAULT_STAGES, "lineage")
)
def test_crash_mid_supersession_leaves_nothing(conn, stage):
    r1 = row()
    publish(conn, cand([r1]))
    c = cand([moved(r1)], source_ref="b2")
    approvals = approve(conn, c, outcome="accepted")
    before = conn.counts()
    seen: list[str] = []

    def fault(at: str) -> None:
        seen.append(at)
        if at == stage:
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError):
        ap.publish_activities(conn, c, approvals=approvals, fault=fault)
    assert stage in seen
    assert conn.counts() == before
    res = ap.publish_activities(conn, c, approvals=approvals)
    assert res.counts["superseded"] == 1


def test_later_corrections_resolve_the_live_head(conn):
    _r1, r2, _c, _res = supersede(conn)
    _old, new = heads(conn)
    r3 = correction(r2, amount=val("-1"), header_change=False)
    res = publish(conn, cand([r3], source_ref="b3"))
    assert res.counts["corrected"] == 1
    assert [r["revision_no"] for r in revisions(conn, new["id"])] == [1, 2]
    # a second header change supersedes the new head; the chain stays linear
    r4 = moved(r3, trade_date=date(2026, 11, 26))
    res = publish(conn, cand([r4], source_ref="b4"))
    assert res.counts["superseded"] == 1
    links = conn.committed.supersessions
    assert len(links) == 2 and links[1]["old_activity_id"] == new["id"]
    live = [a for a in heads(conn) if a["status"] == "effective"]
    assert [a["trade_date"] for a in live] == [date(2026, 11, 26)]


def test_correction_naming_the_superseded_content_is_stale(conn):
    r1, _r2, _c, _res = supersede(conn)
    with pytest.raises(ap.PublishRefused) as info:
        publish(conn, cand([correction(r1, amount=val("-2"))], source_ref="b3"))
    assert info.value.code == "stale_correction"


def test_other_lineages_in_the_batch_publish_normally(conn):
    r1 = row()
    publish(conn, cand([r1]))
    res = publish(conn, cand([moved(r1), row(KEY_B)], source_ref="b2"))
    assert (res.counts["superseded"], res.counts["created"]) == (1, 1)


# ---- decision persister: always owner_pending, never auto ------------------------

A_DAY = tdp.AFTER + timedelta(days=1)
B2_MOVED = tdp.fix(tdp.B1, amount=tdp.val("25"), trade_date=A_DAY, header_change=True)


def _moved_evidence():
    return tdp.RUN1 + [
        tdp.act("snaptrade", f"{tdp.ACCT}:B", A_DAY, cash="25", revision=2)
    ]


def test_persister_reports_header_change_owner_pending_and_writes_nothing(state):
    c = tdp.cand(rows=(B2_MOVED,))
    conn = DecisionConn(state)
    rep = tdp.persist(conn, candidate=c, evidence=_moved_evidence(), apply=True)
    assert rep.statuses[B2_MOVED.lineage_key] == dp.ST_OWNER_PENDING
    assert B2_MOVED.lineage_key not in rep.approvals
    assert tdp.rows(conn.committed) == {}


def test_persister_hands_the_owner_acceptance_to_the_publisher(state):
    c = tdp.cand(rows=(B2_MOVED,))
    mine = str(uuid.UUID(int=77))
    owner_row(
        state,
        tdp.OWNER,
        mine,
        c.revision_ref(B2_MOVED),
        "accepted",
        review=c.candidate_sha256,
    )
    rep = tdp.persist(
        DecisionConn(state), candidate=c, evidence=_moved_evidence(), apply=True
    )
    assert rep.approvals[B2_MOVED.lineage_key] == mine


@pytest.fixture
def state() -> State:
    s = State(epochs={tdp.OWNER: [1]})
    policy(s, tdp.OWNER, tdp.POLICY)
    policy(s, tdp.OWNER, tdp.CPOLICY, mode=dp.CANCEL_MODE)
    return s


# ---- migration text -----------------------------------------------------------------


def test_migration_is_dry_run_by_default_and_never_connects():
    lines: list[str] = []

    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    assert mas.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "CREATE TABLE IF NOT EXISTS activity_supersessions" in text
    assert mas.LIFECYCLE_BI_V2 in text


def test_migration_refuses_the_live_fmp_database():
    lines: list[str] = []
    code = mas.run(
        ["--apply", "--yes", "--database", "openbb_fmp_cache_test"], out=lines.append
    )
    assert code == 2


def test_grants_are_narrow():
    lines: list[str] = []
    assert mas.run(["--emit-grants"], out=lines.append) == 0
    text = "\n".join(
        ln for ln in "\n".join(lines).splitlines() if not ln.startswith("--")
    )
    assert (
        "GRANT SELECT, INSERT ON openbb_portfolio.activity_supersessions TO 'pdp_publisher'"
        in text
    )
    assert (
        "GRANT SELECT ON openbb_portfolio.activity_supersessions TO 'pdp_reader'"
        in text
    )
    assert "UPDATE" not in text and "DELETE" not in text and "*.*" not in text
    assert "GRANT OPTION" not in text


def test_lifecycle_v1_text_is_unchanged_and_v2_only_adds_superseded():
    v1 = next(t for t in mal.TABLES if t.name == mas.LIFECYCLE_BI_V1)
    v2 = next(t for t in mas.TRIGGERS if t.name == mas.LIFECYCLE_BI_V2)
    rev = "NEW.revision_id"
    v1_rule, v2_rule = mal._status_clause(rev), mas._status_clause_v2(rev)
    assert "superseded" not in v1.ddl and v1.ddl.count(v1_rule) == 1
    # v2 is v1 with exactly its status rule swapped: every other check is kept
    assert v2.ddl == v1.ddl.replace(v1_rule, v2_rule).replace(
        mas.LIFECYCLE_BI_V1, mas.LIFECYCLE_BI_V2
    )
    # ... and the swap adds only "cancelled + superseded by THIS revision's link"
    assert v2_rule == (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN activities a "
        "ON a.id = r.activity_id AND a.owner_id = r.owner_id "
        "WHERE r.id = NEW.revision_id AND (a.status = CASE NEW.lifecycle "
        "WHEN 'cancelled' THEN 'rejected' ELSE 'effective' END "
        "OR (NEW.lifecycle = 'cancelled' AND a.status = 'superseded' "
        "AND EXISTS (SELECT 1 FROM activity_supersessions s "
        "WHERE s.owner_id = a.owner_id "
        "AND s.old_activity_id = a.id AND s.retiring_revision_id = r.id))))"
    )


def test_retired_v1_trigger_and_kept_columns_are_declared():
    assert mas.LIFECYCLE_BI_V1 in _migrate._retired_triggers([mas.MIGRATION])
    keep = mal.kept_migrator_columns()
    assert set(mas.MIGRATOR_GUARD_COLUMNS[mas.TABLE]) <= keep[mas.TABLE]
    assert {"account_id", "status"} <= keep["activities"]
    assert "revision_no" in keep["activity_revisions"]


def test_lineage_lookup_skips_superseded_activities():
    assert "NOT EXISTS (SELECT 1 FROM activity_supersessions" in ap.SQL_LINEAGE_LINKS
    assert ap.SQL_LINEAGE_LINKS.endswith("FOR SHARE")
    assert ACCOUNT  # same fixtures as the publisher suite


# ---- rebuild verifier follows the cross-activity link (#1649) -----------------------


def _superseded_world():
    from . import (
        test_rebuild_verifier as trv,
    )  # pylint: disable=import-outside-toplevel

    v, _res, r1, c = trv._activity_world()  # pylint: disable=protected-access
    r2 = moved(r1)
    c2 = replace(c, rows=(r2,), source_ref="b2")
    did = str(uuid.uuid4())
    v.pub.seed_decision(
        c.owner_id,
        did,
        c2.revision_ref(r2),
        1,
        outcome="accepted",
        review=c2.candidate_sha256,
    )
    ap.publish_activities(v.pub, c2, approvals={r2.lineage_key: did})
    v.state = v.pub.committed
    return trv, v


def test_verifier_rebuilds_a_supersession_generation():
    trv, v = _superseded_world()
    out = trv.verify(v, "activities", 2)
    assert out.status == trv.rv.STATUS_MATCH_WITHOUT_MIRROR, out.as_dict()
    assert out.rows == 2  # the new activity's revision 1 and the retiring one
    assert out.checks["supersessions"] == trv.rv.OK
    assert out.checks["revisions.content_sha256"] == trv.rv.OK


def test_verifier_flags_a_missing_supersession_link():
    trv, v = _superseded_world()
    v.state.supersessions.clear()
    out = trv.verify(v, "activities", 2)
    assert out.status == trv.rv.STATUS_MISMATCH
    assert "supersessions" in out.mismatches

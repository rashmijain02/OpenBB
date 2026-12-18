"""As-of and as-known-at activity reads over in-force intervals (#1684, #1653 I2).

Acceptance A1-A16, A19-A21 of ``specs/gh-1653-activity-asof/design.md``, with
the owner's decisions Q1-Q8 and the final-review notes R1 (the pre-#1643
erasure flag ``p`` compares tombstones with the owner's earliest *written*
interval across all chains) and R2 (with ``p`` set, any revision gap the
omission rule did not drop is ``history_unavailable``).

The repository is the reference model in ``read_api_fakes`` (raw intervals,
generations, revisions, lifecycles, tombstones). Every expected answer below is
written by hand from the design's section 9 worked example, never computed
from the model. ``test_read_api_as_known_at_live_1684`` runs the same
expectations against the SQL on MySQL 8.4. Synthetic data only.
"""

# ruff: noqa: D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name,too-many-locals

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.service import ReadService

from .read_api_fakes import (
    ACCOUNT,
    NOW,
    OTHER_ACCOUNT,
    OWNER,
    Chain,
    History,
    KnownRepository,
    header,
    seeded_store,
)

US = timedelta(microseconds=1)
UTC = timezone.utc
EST = timezone(timedelta(hours=-5))


def at(day: int, hour: int = 10) -> datetime:
    return datetime(2026, 2, day, hour)


T1, T2, T3, T4, T5, E, T7 = at(1), at(2), at(3), at(4), at(5), at(6), at(7)
X = "70000000-0000-4000-8000-00000000000a"
Y = "70000000-0000-4000-8000-00000000000b"
Z = "70000000-0000-4000-8000-00000000000c"


def utc(naive: datetime) -> datetime:
    return naive.replace(tzinfo=UTC)


class World:
    """The design's worked example (section 9), built step by step."""

    def __init__(self) -> None:
        self.store = seeded_store()
        self.h = History()
        self.chain = Chain(self.h)
        self.h.headers += [
            header(X, date(2026, 1, 5)),
            header(Y, date(2026, 1, 20), klass="dividend"),
            header(Z, date(2026, 1, 28), klass="sell"),
        ]
        self.g: dict[int, str] = {}
        self.now = NOW

    def svc(self, **kw) -> ReadService:
        return ReadService(
            KnownRepository(self.store, self.h), clock=lambda: self.now, **kw
        )

    def through(self, step: int) -> World:
        c = self.chain
        plan = {
            1: lambda: c.publish(T1, [(X, 1, "active", "10"), (Y, 1, "active", "5")]),
            2: lambda: c.publish(T2, [(X, 2, "active", "12")]),
            3: lambda: c.publish(T3, [(Z, 1, "active", "3")], source="snaptrade"),
            4: lambda: c.publish(T4, [(Y, 2, "cancelled", "5")]),
            5: lambda: c.publish(T5, [(Z, 2, "active", "4")], source="snaptrade"),
            6: lambda: c.erase(E, [self.g[3], self.g[5]], restore=self.g[4]),
            7: lambda: c.publish(T7, [(X, 3, "active", "15")]),
        }
        for n in range(len(self.g) + 1, step + 1):
            self.g[n] = plan[n]()
        return self

    def read(self, svc=None, **kw):
        return (svc or self.svc()).read_resource(OWNER, ACCOUNT, "activities", **kw)


def rows(env) -> set[tuple[str, int, str]]:
    return {(r["id"], r["revision_no"], r["units"]) for r in env["data"]}


def codes(env) -> list[str]:
    return [w["code"] for w in env["warnings"]]


MISS, ERASED = "miss", "erased"
X1, X2, X3 = (X, 1, "10"), (X, 2, "12"), (X, 3, "15")
Y1, Z1, Z2 = (Y, 1, "5"), (Z, 1, "3"), (Z, 2, "4")
OMITTED = "erased_revisions_omitted"

# (cut start, cut end (exclusive)) -> answer per column (after step 5, 6, 7)
TABLE = [
    ((None, T1), (MISS, MISS, MISS)),
    ((T1, T2), ({X1, Y1}, {X1, Y1}, {X1, Y1})),
    ((T2, T3), ({X2, Y1}, {X2, Y1}, {X2, Y1})),
    ((T3, T4), ({X2, Y1, Z1}, ERASED, ERASED)),
    ((T4, T5), ({X2, Z1}, ({X2}, OMITTED), ({X2}, OMITTED))),
    ((T5, E), ({X2, Z2}, ERASED, ERASED)),
    ((E, T7), (None, ({X2}, OMITTED), ({X2}, OMITTED))),
    ((T7, None), (None, None, ({X3}, OMITTED))),
]
CASES = [
    pytest.param(step, k, want, id=f"step{step}-{k:%dT%H:%M:%S.%f}")
    for (lo, hi), answers in TABLE
    for step, want in zip((5, 6, 7), answers)
    if want is not None
    for k in (lo or at(1, 9), (hi or at(8)) - US)
    if not (step == 5 and k >= E)
]


def check(env, want) -> None:
    if want == MISS:
        assert (env["cache_state"], env["data"], env["meta"]["coverage"]) == (
            "miss",
            None,
            None,
        )
        assert codes(env) == []
    elif want == ERASED:
        assert (env["cache_state"], env["data"]) == ("miss", None)
        assert codes(env) == ["generation_erased"]
    else:
        expected, *warning = want if isinstance(want, tuple) else (want,)
        assert rows(env) == expected
        assert env["cache_state"] == "hit"
        assert codes(env) == list(warning)


# ---- A1, A2, A3: the worked example ------------------------------------------------


@pytest.mark.parametrize("step,k,want", CASES)
def test_a2_worked_example_every_cut(step, k, want):
    w = World().through(step)
    check(w.read(as_known_at=utc(k)), want)


def test_a1_before_the_first_interval_is_a_plain_miss():
    w = World().through(7)
    env = w.read(as_known_at=utc(T1 - US))
    check(env, MISS)
    assert env["meta"]["generation"] is None


def test_a3_correction_changes_only_cuts_at_or_after_its_first_interval():
    w = World().through(2)
    assert rows(w.read(as_known_at=utc(T2 - US))) == {X1, Y1}
    assert rows(w.read(as_known_at=utc(T2))) == {X2, Y1}
    w.through(7)  # later corrections never change an earlier report (FR-059)
    assert rows(w.read(as_known_at=utc(T2 - US))) == {X1, Y1}


@pytest.mark.parametrize(
    "as_of,step,want",
    [
        # D(T) 2026-01-25 (caller's offset), K = T = 2026-01-25T17:00Z < t1
        (datetime(2026, 1, 25, 12, tzinfo=EST), 7, MISS),
        # K = 2026-02-04T17:00Z in [t4, t5), D(T) = 2026-02-04
        (datetime(2026, 2, 4, 12, tzinfo=EST), 5, {X2, Z1}),
        (datetime(2026, 2, 4, 12, tzinfo=EST), 6, ({X2}, OMITTED)),
        (datetime(2026, 2, 4, 12, tzinfo=EST), 7, ({X2}, OMITTED)),
    ],
)
def test_a2_business_cut_examples_as_of_alone(as_of, step, want):
    w = World().through(step)
    check(w.read(as_of=as_of), want)


def test_a2_business_cut_with_both_parameters():
    w = World().through(7)
    env = w.read(as_of=datetime(2026, 1, 25, 12, tzinfo=EST), as_known_at=utc(T2) + US)
    assert rows(env) == {X2, Y1}
    assert env["meta"]["business_date"] == "2026-01-25"
    assert env["meta"]["as_known_at"] == "2026-02-02T10:00:00.000001Z"
    assert env["meta"]["as_of"] == "2026-01-25T17:00:00Z"


# ---- A4: cancelled, then reinstated -------------------------------------------------


def test_a4_cancelled_then_reinstated_is_excluded_exactly_between_the_starts():
    w = World().through(4)
    t8 = at(8)
    w.chain.publish(t8, [(Y, 3, "active", "6")])
    assert (Y, 1, "5") in rows(w.read(as_known_at=utc(T4 - US)))
    assert Y not in {r[0] for r in rows(w.read(as_known_at=utc(T4)))}
    assert Y not in {r[0] for r in rows(w.read(as_known_at=utc(t8 - US)))}
    assert (Y, 3, "6") in rows(w.read(as_known_at=utc(t8)))


# ---- A5, A6: as_of and as_known_at together -----------------------------------------


def test_a5_as_of_alone_equals_as_known_at_plus_end_date_in_callers_offset():
    w = World().through(7)
    t = datetime(2026, 2, 4, 23, 30, tzinfo=EST)  # 2026-02-05T04:30Z
    alone = w.read(as_of=t)
    explicit = w.read(as_known_at=t, end_date=date(2026, 2, 4))
    assert alone["data"] == explicit["data"]
    assert alone["meta"]["business_date"] == "2026-02-04"
    same_instant = t.astimezone(UTC)  # 2026-02-05 in UTC
    other = w.read(as_of=same_instant)
    assert other["meta"]["business_date"] == "2026-02-05"
    assert alone["meta"]["as_of"] == other["meta"]["as_of"]


def test_a5_two_offsets_of_one_instant_have_different_cursor_scopes():
    w = World().through(7)
    w.chain.publish(at(8), [(Y, 3, "active", "6"), (Z, 3, "active", "7")])
    t = datetime(2026, 2, 8, 23, 30, tzinfo=EST)
    first = w.read(as_of=t, limit=1)
    cursor = first["pagination"]["next_cursor"]
    assert cursor is not None
    with pytest.raises(errors.InvalidCursor):
        w.read(as_of=t.astimezone(UTC), cursor=cursor, limit=1)
    w.read(as_of=t, cursor=cursor, limit=1)  # same scope continues


def test_a6_both_parameters_with_k_earlier_and_later_than_t():
    w = World().through(7)
    t = datetime(2026, 1, 25, 12, tzinfo=UTC)  # business cut: X and Y only
    early = w.read(as_of=t, as_known_at=utc(T1))  # K later than T
    assert rows(early) == {X1, Y1}
    late = w.read(as_of=t, as_known_at=utc(T7))
    assert rows(late) == {X3}
    k_before_t = w.read(as_of=utc(at(20)), as_known_at=utc(T2))
    assert rows(k_before_t) == {X2, Y1}
    assert k_before_t["meta"]["business_date"] == "2026-02-20"


def test_business_cut_excludes_known_later_trades_and_takes_the_earlier_bound():
    w = World().through(5)
    k = utc(T3)  # Z r1 (trade 2026-01-28) is known at K
    assert rows(w.read(as_known_at=k)) == {X2, Y1, Z1}
    cut = w.read(as_of=datetime(2026, 1, 25, 12, tzinfo=UTC), as_known_at=k)
    assert rows(cut) == {X2, Y1}
    narrow = w.read(
        as_of=datetime(2026, 1, 30, tzinfo=UTC),
        as_known_at=k,
        end_date=date(2026, 1, 10),
    )
    assert rows(narrow) == {X2}
    wide = w.read(
        as_of=datetime(2026, 1, 25, tzinfo=UTC),
        as_known_at=k,
        end_date=date(2026, 12, 1),
    )
    assert rows(wide) == {X2, Y1}


# ---- A7: erasure --------------------------------------------------------------------


def test_a7_erased_history_is_labelled_and_never_verified_empty():
    w = World().through(6)
    for r in w.h.revisions:  # cancel every surviving revision: an empty page
        w.h.lifecycles[r["id"]] = "cancelled"
    env = w.read(as_known_at=utc(E))
    assert env["data"] == [] and env["cache_state"] == "hit"
    assert codes(env) == [OMITTED]


def test_verified_empty_needs_first_page_no_cut_and_no_erasure():
    w = World().through(4)
    for r in w.h.revisions:
        w.h.lifecycles[r["id"]] = "cancelled"
    env = w.read(as_known_at=utc(T4))
    assert (env["data"], env["cache_state"]) == ([], "verified-empty")
    dated = w.read(as_known_at=utc(T4), end_date=date(2026, 12, 31))
    assert dated["cache_state"] == "hit"
    with_as_of = w.read(as_of=utc(T4))
    assert with_as_of["cache_state"] == "hit"


# ---- A8: a shared activity lost a middle revision -----------------------------------


S = "70000000-0000-4000-8000-00000000000d"


def _shared_world():
    """S r1 (CSV, t1), S r2 (SnapTrade, t2), other CSV publish at t2b, S r3 (t3).

    The SnapTrade generation is erased at E (it is not the head, so no
    restore): intervals g1 [t1,t2), erased [t2,t2b), g2b [t2b,t3), g3 [t3,-).
    """
    w = World()
    w.h.headers.append(header(S, date(2026, 1, 10)))
    c = w.chain
    c.publish(T1, [(S, 1, "active", "1")])
    g2 = c.publish(T2, [(S, 2, "active", "2")], source="snaptrade")
    c.publish(at(2, 12), [(X, 1, "active", "10")])
    c.publish(T3, [(S, 3, "active", "3")])
    del w.h.generations[g2]
    for i in w.h.intervals:
        if i["generation_id"] == g2:
            i["generation_id"] = None
    w.h.revisions = [r for r in w.h.revisions if r["generation_id"] != g2]
    w.h.tombstones.append((OWNER, E))
    return w


def test_a8_shared_activity_omitted_only_when_the_erased_revision_may_be_known():
    w = _shared_world()
    before = w.read(as_known_at=utc(T2 - US))
    assert rows(before) == {(S, 1, "1")} and codes(before) == []
    erased_pick = w.read(as_known_at=utc(T2))
    assert codes(erased_pick) == ["generation_erased"]
    omitted = w.read(as_known_at=utc(at(2, 12)))
    assert rows(omitted) == {X1}  # S omitted, never served at r1
    assert codes(omitted) == [OMITTED]
    after = w.read(as_known_at=utc(T3))
    assert (S, 3, "3") in rows(after)


# ---- A9, A10: clock step back, same microsecond -------------------------------------


def test_a9_clock_step_back_is_not_known_before_its_clamped_start_and_not_rolled_back():
    w = World()
    s0, s1, s2 = at(1), at(3), at(2)
    w.chain.publish(s0, [(X, 1, "active", "10")])
    w.chain.publish(s1, [(Y, 1, "active", "5")])
    # stamp s2 < s1: the interval is clamped to s1, published_at stays s2
    w.chain.publish(s2, [(X, 2, "active", "12")], stamp=s2)
    env = w.read(as_known_at=utc(s2 + timedelta(hours=1)))
    assert env["meta"]["generation"]["number"] == 1  # the snapshot pick agrees
    assert rows(env) == {X1}
    assert env["cache_state"] == "hit"
    assert "rolled_back" not in codes(env)
    assert env["meta"]["generation"]["rolled_back"] is False
    assert rows(w.read(as_known_at=utc(s1))) == {X2, Y1}


def test_a10_same_microsecond_intervals_both_known_at_t_neither_before():
    w = World()
    t = at(3)
    w.chain.publish(at(1), [(Z, 1, "active", "3")])
    w.chain.publish(t, [(X, 1, "active", "10")])
    w.chain.publish(t, [(Y, 1, "active", "5")])
    assert rows(w.read(as_known_at=utc(t))) == {X1, Y1, Z1}
    assert rows(w.read(as_known_at=utc(t - US))) == {Z1}


# ---- A11, A13, A14: pagination --------------------------------------------------------


def _three(w: World) -> World:
    w.through(7)
    w.chain.publish(at(8), [(Y, 3, "active", "6"), (Z, 3, "active", "7")])
    return w


def test_a11_backfilled_intervals_read_like_written_and_backfill_between_pages():
    w = _three(World())
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    w.h.tombstones.clear()
    first = w.read(as_known_at=utc(at(9)), limit=1)
    assert len(first["data"]) == 1
    gid = "50000000-0000-4000-8000-0000000000ff"  # an earlier generation
    w.h.generations[gid] = {
        "owner_id": OWNER,
        "account_id": ACCOUNT,
        "resource": "activities",
        "generation_no": 0,
        "published_at": at(1, 1),
    }
    w.h.intervals.append(
        {
            "id": 99,
            "owner_id": OWNER,
            "account_id": ACCOUNT,
            "resource": "activities",
            "generation_id": gid,
            "generation_no": 0,
            "in_force_from": at(1, 1),
            "in_force_to": T1,
            "opened_by": "backfill",
        }
    )
    with pytest.raises(errors.GenerationChanged):
        w.read(
            as_known_at=utc(at(9)), cursor=first["pagination"]["next_cursor"], limit=1
        )


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a13_walking_a_settled_cut_survives_later_publishes(limit):
    w = _three(World())
    k = utc(at(9))
    seen, cursor, n = [], None, 0
    while True:
        env = w.read(as_known_at=k, cursor=cursor, limit=limit)
        seen += [(r["id"], r["revision_no"]) for r in env["data"]]
        cursor = env["pagination"]["next_cursor"]
        if cursor is None:
            break
        n += 1  # a publish after K between pages (reuses no number here)
        w.chain.publish(at(10 + n), [(X, 3 + n, "active", "1")])
    assert seen == [(X, 3), (Y, 3), (Z, 3)]


def test_a13_number_reuse_after_head_erasure_between_pages_keeps_the_pin():
    w = World()
    g1 = w.chain.publish(T1, [(X, 1, "active", "10"), (Y, 1, "active", "5")])
    g2 = w.chain.publish(T2, [(Z, 1, "active", "3")], source="snaptrade")
    w.chain.erase(E, [g2], restore=g1)  # head erased: number 2 is free again
    k = utc(E)
    first = w.read(as_known_at=k, limit=1)
    g3 = w.chain.publish(T7, [(X, 2, "active", "12")])
    assert w.h.generations[g3]["generation_no"] == 2
    nxt = w.read(as_known_at=k, cursor=first["pagination"]["next_cursor"], limit=1)
    assert first["data"] + nxt["data"] == w.read(as_known_at=k)["data"]
    assert rows(w.read(as_known_at=k)) == {X1, Y1}
    assert rows(w.read(as_known_at=utc(T7))) == {X2, Y1}


def test_a13_erasure_between_pages_refuses_the_next_page():
    w = World().through(5)
    first = w.read(as_known_at=utc(T4), limit=1)
    w.through(6)
    with pytest.raises(errors.GenerationChanged):
        w.read(as_known_at=utc(T4), cursor=first["pagination"]["next_cursor"], limit=1)


def test_a14_cursor_of_another_scope_is_invalid():
    w = _three(World())
    k = utc(at(9))
    cursor = w.read(as_known_at=k, limit=1)["pagination"]["next_cursor"]
    for other in (
        {"as_known_at": k + US},
        {"as_known_at": k, "as_of": k},
        {"as_known_at": k, "start_date": date(2026, 1, 1)},
        {"as_known_at": k, "end_date": date(2026, 12, 1)},
        {},  # the current read
    ):
        with pytest.raises(errors.InvalidCursor):
            w.read(cursor=cursor, limit=1, **other)


# ---- A15: future and unsettled cuts ---------------------------------------------------


def test_a15_future_cut_is_refused_explicit_and_via_as_of():
    w = World().through(7)
    w.now = at(9)
    with pytest.raises(errors.InvalidRequest, match="as_known_at is in the future"):
        w.read(as_known_at=utc(at(9)) + US)
    with pytest.raises(errors.InvalidRequest, match="as_of is in the future"):
        w.read(as_of=utc(at(9)) + US)
    with pytest.raises(errors.InvalidRequest, match="as_known_at is in the future"):
        w.read(as_of=utc(at(8)), as_known_at=utc(at(9)) + US)


def test_a15_cut_within_the_settle_horizon_is_unsettled():
    w = World().through(7)
    w.now = at(9)
    assert "as_known_at_unsettled" in codes(
        w.read(as_known_at=utc(at(9) - timedelta(minutes=5)) + US)
    )
    assert "as_known_at_unsettled" not in codes(
        w.read(as_known_at=utc(at(9) - timedelta(minutes=5)))
    )
    custom = w.svc(settle_horizon=timedelta(minutes=30))
    assert "as_known_at_unsettled" in codes(
        w.read(custom, as_known_at=utc(at(9) - timedelta(minutes=20)))
    )


def test_a15_miss_within_the_settle_horizon_is_unsettled():
    # no interval yet: a plain miss, but the answer may still change
    w = World()
    w.now = at(9)
    near = utc(at(9) - timedelta(minutes=5)) + US
    env = w.read(as_known_at=near)
    assert (env["cache_state"], codes(env)) == ("miss", ["as_known_at_unsettled"])
    settled = w.read(as_known_at=utc(at(9) - timedelta(minutes=5)))
    assert (settled["cache_state"], codes(settled)) == ("miss", [])
    # the pick is erased and K is unsettled
    w = World().through(6)
    w.now = T5 + timedelta(minutes=2)
    env = w.read(as_known_at=utc(T5 + timedelta(minutes=1)))
    assert env["cache_state"] == "miss"
    assert codes(env) == ["generation_erased", "as_known_at_unsettled"]


def test_settle_horizon_default_is_five_minutes():
    from portfolio_utils.portfolio_db.read_api import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        settings,
    )

    assert timedelta(minutes=5) == settings.SETTLE_HORIZON


# ---- A16: history_unavailable is request scoped ---------------------------------------


def _unavailable(w: World, **kw) -> None:
    with pytest.raises(errors.HistoryUnavailable) as info:
        w.read(**kw)
    assert info.value.status == 409
    assert info.value.code == "history_unavailable"


def test_a16_missing_lifecycle_fails_the_request_closed():
    w = World().through(7)
    x3 = next(r["id"] for r in w.h.revisions if r["revision_no"] == 3)
    del w.h.lifecycles[x3]
    _unavailable(w, as_known_at=utc(T7))
    # another window (Y/Z only) or an earlier cut does not touch the cause
    assert w.read(as_known_at=utc(T7), start_date=date(2026, 1, 6))["data"] == []
    assert rows(w.read(as_known_at=utc(T7 - US))) == {X2}


def test_a16_surviving_generation_without_an_interval():
    w = World().through(2)
    w.h.intervals = [i for i in w.h.intervals if i["generation_id"] != w.g[2]]
    w.h.intervals[0]["in_force_to"] = None
    _unavailable(w, as_known_at=utc(T2))
    check(w.read(as_known_at=utc(T1 - US)), MISS)  # before the first interval


def test_a16_unexplained_gap_on_a_returned_row():
    w = _shared_world()
    erased = [i for i in w.h.intervals if i["generation_id"] is None]
    w.h.intervals = [i for i in w.h.intervals if i["generation_id"] is not None]
    w.h.intervals[0]["in_force_to"] = at(2, 12)
    w.h.tombstones.clear()
    assert erased  # the erasure left no interval trace (pre-#1643)
    _unavailable(w, as_known_at=utc(at(2, 12)))
    window = w.read(as_known_at=utc(at(2, 12)), end_date=date(2026, 1, 9))
    assert rows(window) == {X1}


# ---- 3.5, R1, R2: erasure before #1643 ------------------------------------------------


def test_pre_1643_erasure_labels_every_answer_and_forbids_verified_empty():
    w = World().through(2)
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    w.h.tombstones.append((OWNER, T3))
    for r in w.h.revisions:
        w.h.lifecycles[r["id"]] = "cancelled"
    env = w.read(as_known_at=utc(T2))
    assert (env["data"], env["cache_state"], codes(env)) == ([], "hit", [OMITTED])


def test_r1_flag_compares_with_the_owners_earliest_written_interval_on_any_chain():
    w = World().through(2)
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    w.h.tombstones.append((OWNER, T3))
    # a written interval on another chain of the owner, before the tombstone
    w.h.intervals.append(
        {
            "id": 50,
            "owner_id": OWNER,
            "account_id": OTHER_ACCOUNT,
            "resource": "positions",
            "generation_id": None,
            "generation_no": 1,
            "in_force_from": T2,
            "in_force_to": None,
            "opened_by": "publish",
        }
    )
    assert codes(w.read(as_known_at=utc(T2))) == []


def test_r2_with_the_flag_any_served_revision_gap_is_refused():
    w = _shared_world()
    # served at r1 because the erased interval starts after K (t2 > K) ...
    assert rows(w.read(as_known_at=utc(T2 - US))) == {(S, 1, "1")}
    # ... but with a pre-#1643 erasure on record that gap is not provable
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    _unavailable(w, as_known_at=utc(T2 - US))


def _cancelled_gap_world() -> World:
    """S r1 active (g1, t1), S r2 cancelled (g2, t2), S r4 active (g4, t4).

    g3 (t3) also carried S r3, which is gone with no erased interval left
    (a pre-#1643 erasure). At K in [t3, t4) the pick is r2: cancelled, with
    an unexplained gap to r4.
    """
    w = World()
    w.h.headers.append(header(S, date(2026, 1, 10)))
    c = w.chain
    c.publish(T1, [(S, 1, "active", "1")])
    c.publish(T2, [(S, 2, "cancelled", "2")])
    g3 = c.publish(T3, [(S, 3, "active", "3"), (X, 1, "active", "10")])
    c.publish(T4, [(S, 4, "active", "4")])
    w.h.revisions = [
        r
        for r in w.h.revisions
        if not (r["generation_id"] == g3 and r["activity_id"] == S)
    ]
    return w


def test_cancelled_pick_with_an_unexplained_gap_fails_closed():
    w = _cancelled_gap_world()
    _unavailable(w, as_known_at=utc(T3))  # not a hit with S silently absent
    _unavailable(w, as_known_at=utc(T2))  # the gap r2 -> r4 is K independent
    _unavailable(w, as_known_at=utc(T4 - US))
    # same answer as when r2 is active
    r2 = next(r["id"] for r in w.h.revisions if r["revision_no"] == 2)
    w.h.lifecycles[r2] = "active"
    _unavailable(w, as_known_at=utc(T3))
    w.h.lifecycles[r2] = "cancelled"
    # at r1 (no gap to r2) and at r4 the cut still answers
    assert rows(w.read(as_known_at=utc(T2 - US))) == {(S, 1, "1")}
    assert (S, 4, "4") in rows(w.read(as_known_at=utc(T4)))
    # a window that does not touch S answers
    assert rows(w.read(as_known_at=utc(T3), start_date=date(2026, 1, 11))) == set()


def test_r2_cancelled_pick_with_a_served_gap_and_the_flag_fails_closed():
    w = _shared_world()
    s1 = next(
        r["id"]
        for r in w.h.revisions
        if r["activity_id"] == S and r["revision_no"] == 1
    )
    w.h.lifecycles[s1] = "cancelled"
    # without the flag a cancelled r1 is simply not returned ...
    assert rows(w.read(as_known_at=utc(T2 - US))) == set()
    # ... with a pre-#1643 erasure on record its gap is not provable either
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    _unavailable(w, as_known_at=utc(T2 - US))


def test_cancelled_pick_without_a_gap_stays_filtered():
    w = World().through(4)
    for i in w.h.intervals:
        i["opened_by"] = "backfill"
    w.h.tombstones.append((OWNER, T1 - US))  # p = 1
    env = w.read(as_known_at=utc(T4))
    assert Y not in {r[0] for r in rows(env)} and codes(env) == [OMITTED]


# ---- A19, A20, A21 --------------------------------------------------------------------


def test_a19_another_owners_account_is_not_found():
    w = World().through(7)
    with pytest.raises(errors.NotFound):
        w.svc().read_resource(OWNER, OTHER_ACCOUNT, "activities", as_known_at=utc(T7))


def test_a20_envelope_private_no_model_and_no_rolled_back():
    w = World().through(7)
    env = w.read(as_known_at=utc(T7))
    assert env["privacy_classification"] == "private_no_model"
    assert env["meta"]["privacy_classification"] == "private_no_model"
    assert env["meta"]["coverage"] is None
    assert env["meta"]["generation"]["in_force_from"] == "2026-02-07T10:00:00Z"
    assert env["pagination"]["generation_id"] == w.g[7]


@pytest.mark.parametrize("resource", ["positions", "balances"])
def test_a21_as_known_at_on_snapshots_is_refused(resource):
    w = World()
    with pytest.raises(errors.InvalidRequest, match="activities only"):
        w.svc().read_resource(OWNER, ACCOUNT, resource, as_known_at=utc(T1))


def test_a21_snapshot_as_of_in_the_future_is_unchanged():
    w = World()
    env = w.svc().read_resource(
        OWNER, ACCOUNT, "positions", as_of=utc(NOW) + timedelta(days=1)
    )
    assert env["cache_state"] in ("miss", "hit")


def test_naive_as_known_at_is_refused():
    with pytest.raises(errors.InvalidRequest, match="timezone-qualified"):
        World().read(as_known_at=T1)

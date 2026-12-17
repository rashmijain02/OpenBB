"""Repository-protocol contract for account mappings (#1557, #1611).

One suite, run against every :class:`MappingRepository`: the in-memory
repository (``test_mapping_repo_contract.py``, always) and the MySQL repository
(``test_mapping_repo_live.py``, throwaway server only). A subclass supplies a
``world`` fixture returning a :class:`World`. Ids are UUIDs and the owners,
households and bindings named by the world exist in the store, so the MySQL
foreign keys hold. All data is synthetic.
"""

# ruff: noqa: S101,D101,D102,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import mapping as m

INST = "Fidelity Investments"
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)
DIGEST_A = "a" * 64  # stands in for an HMAC-SHA-256 hex digest
DIGEST_B = "b" * 64


@dataclass
class World:
    """A repository plus store rows the contract may reference."""

    repo: m.MappingRepository
    owner: str
    other_owner: str
    household: str
    other_household: str
    binding: str
    other_binding: str


def uid() -> str:
    return str(uuid.uuid4())


def disc(
    w: World,
    pid: str,
    *,
    owner_binding: bool = True,
    conn: str | None = "conn-1",
    rtype: str | None = "Individual",
    masked: str = "****1234",
    opening: date | None = None,
    ref: str | None = None,
    currency: str | None = "USD",
    inst: str | None = INST,
) -> m.DiscoveredAccount:
    return m.DiscoveredAccount(
        binding_id=w.binding if owner_binding else w.other_binding,
        provider_account_id=pid,
        connection_id=conn,
        institution_name=inst,
        masked_number=masked,
        account_type=rtype,
        category="investment",
        status="open",
        opening_date=opening,
        institution_ref=ref,
        currency=currency,
    )


def account(w: World, label: str = "Fidelity Individual ****1234", **kw):
    owner = kw.pop("owner", w.owner)
    household = kw.pop("household", w.household)
    return m.CanonicalAccount(
        id=kw.pop("id", uid()),
        owner_id=owner,
        household_id=household,
        account_kind=kw.pop("account_kind", "investment"),
        institution=kw.pop("institution", INST),
        masked_label=label,
        base_currency=kw.pop("base_currency", "USD"),
        **kw,
    )


def decision(w: World, key: str, action: str = "exclude", **kw) -> m.MappingDecision:
    return m.MappingDecision(
        id=kw.pop("id", uid()),
        owner_id=kw.pop("owner", w.owner),
        source_key=key,
        action=action,
        decided_by="owner",
        decided_at=kw.pop("at", T0),
        target_account_id=kw.pop("target", None),
        review_item_id=kw.pop("item", None),
        evidence=kw.pop("evidence", ()),
    )


def link(w: World, rec: m.DiscoveredAccount, dec: m.MappingDecision, **kw):
    return m.SourceLink(
        id=kw.pop("id", uid()),
        owner_id=dec.owner_id,
        account_id=kw.pop("account_id", None),
        source_key=rec.source_key,
        binding_id=rec.binding_id,
        remote_account_id=rec.provider_account_id,
        link_state=kw.pop("state", "excluded"),
        decision_id=dec.id,
        effective_from=kw.pop("at", T0),
    )


def item(w: World, key: str, **kw) -> m.ReviewItem:
    return m.ReviewItem(
        id=kw.pop("id", uid()),
        owner_id=kw.pop("owner", w.owner),
        source_key=key,
        kind=kw.pop("kind", "mapping_required"),
        suggestions=kw.pop("suggestions", ()),
        created_at=kw.pop("at", T0),
        **kw,
    )


def engine(w: World) -> m.MappingEngine:
    return m.MappingEngine(
        w.repo,
        allowed_institutions=(INST,),
        id_factory=uid,
        default_household_id=w.household,
    )


def ask(w: World, key: str, action: str, target: str | None = None, at=T0):
    return engine(w).decide(
        m.DecisionRequest(
            owner_id=w.owner,
            source_key=key,
            action=action,
            decided_by="owner",
            target_account_id=target,
        ),
        now=at,
    )


class MappingRepositoryContract:
    """Behaviour every :class:`MappingRepository` must share."""

    # ---- accounts --------------------------------------------------------

    def test_account_round_trip_with_identity_attributes(self, world: World):
        a = account(world, account_type="Individual", opening_date=date(2020, 1, 2))
        b = account(world, "Fidelity Roth IRA ****5678", lifecycle="active")
        world.repo.add_account(a)
        world.repo.add_account(b)
        assert sorted(world.repo.list_accounts(world.owner), key=lambda x: x.id) == (
            sorted([a, b], key=lambda x: x.id)
        )

    def test_account_listing_is_owner_scoped(self, world: World):
        world.repo.add_account(account(world))
        other = account(world, owner=world.other_owner, household=world.other_household)
        world.repo.add_account(other)
        assert world.repo.list_accounts(world.other_owner) == (other,)
        assert other not in world.repo.list_accounts(world.owner)

    def test_duplicate_account_id_is_refused_with_reason(self, world: World):
        a = account(world)
        world.repo.add_account(a)
        with pytest.raises(m.MappingError) as info:
            world.repo.add_account(account(world, "other ****0001", id=a.id))
        assert info.value.reason == "account_exists"

    # ---- discoveries and rejections -------------------------------------

    def test_discovery_round_trip_keeps_every_field(self, world: World):
        rec = disc(world, "p1", opening=date(2019, 5, 6), ref=DIGEST_A)
        bare = disc(world, "p2", conn=None, rtype=None, currency=None)
        world.repo.add_discovery(world.owner, rec)
        world.repo.add_discovery(world.owner, bare)
        assert tuple(world.repo.list_discoveries(world.owner)) == (rec, bare)

    def test_rediscovery_refreshes_in_place(self, world: World):
        world.repo.add_discovery(world.owner, disc(world, "p1"))
        world.repo.add_discovery(world.owner, disc(world, "p2"))
        fresh = disc(world, "p1", masked="****9999", ref=DIGEST_B)
        world.repo.add_discovery(world.owner, fresh)
        got = world.repo.list_discoveries(world.owner)
        assert len(got) == 2
        assert got[0] == fresh

    def test_discoveries_are_owner_scoped(self, world: World):
        world.repo.add_discovery(world.owner, disc(world, "p1"))
        other = disc(world, "p9", owner_binding=False)
        world.repo.add_discovery(world.other_owner, other)
        assert tuple(world.repo.list_discoveries(world.other_owner)) == (other,)
        assert other not in world.repo.list_discoveries(world.owner)

    def test_rejections_round_trip_and_owner_scope(self, world: World):
        rej = m.Rejection("snaptrade:x:p1", "p1", "institution_not_allowed")
        world.repo.add_rejection(world.owner, rej)
        assert tuple(world.repo.list_rejections(world.owner)) == (rej,)
        assert tuple(world.repo.list_rejections(world.other_owner)) == ()

    # ---- decisions and links --------------------------------------------

    def test_decisions_append_in_order_with_evidence(self, world: World):
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        ev = (
            m.Evidence("institution", True, "moderate"),
            m.Evidence("masked_suffix", None, "weak"),
            m.Evidence("opening_date", False, "strong"),
        )
        first = decision(world, rec.source_key, evidence=ev)
        second = decision(world, rec.source_key, at=T1)
        world.repo.append_decision(first)
        world.repo.append_decision(second)
        assert tuple(world.repo.list_decisions(world.owner)) == (first, second)
        assert tuple(world.repo.list_decisions(world.other_owner)) == ()

    def test_link_insert_close_and_history_order(self, world: World):
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        acct = account(world)
        world.repo.add_account(acct)
        d1 = decision(world, rec.source_key)
        d2 = decision(world, rec.source_key, "include_new", target=acct.id, at=T1)
        l1 = link(world, rec, d1)
        world.repo.append_decision(d1)
        world.repo.add_link(l1)
        world.repo.append_decision(d2)
        world.repo.close_link(world.owner, l1.id, T1, "excluded")
        l2 = link(world, rec, d2, account_id=acct.id, state="included", at=T1)
        world.repo.add_link(l2)
        got = tuple(world.repo.list_links(world.owner))
        assert got == (
            m.SourceLink(**{**l1.__dict__, "effective_to": T1}),
            l2,
        )
        assert tuple(world.repo.list_links(world.other_owner)) == ()

    def test_close_unknown_or_foreign_link_is_refused(self, world: World):
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        d1 = decision(world, rec.source_key)
        world.repo.append_decision(d1)
        l1 = link(world, rec, d1)
        world.repo.add_link(l1)
        for owner, link_id in ((world.owner, uid()), (world.other_owner, l1.id)):
            with pytest.raises(m.MappingError) as info:
                world.repo.close_link(owner, link_id, T1, "excluded")
            assert info.value.reason == "link_not_found"
        assert world.repo.list_links(world.owner)[0].effective_to is None

    # ---- review items ----------------------------------------------------

    def test_review_item_round_trip_and_resolution(self, world: World):
        acct = account(world)
        world.repo.add_account(acct)
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        sug = m.MatchSuggestion(
            acct.id,
            (
                m.Evidence("institution", True, "moderate"),
                m.Evidence("institution_ref", None, "strong"),
            ),
        )
        it = item(
            world,
            rec.source_key,
            kind="continuity",
            suggestions=(sug,),
            predecessor_source_key="snaptrade:b:old",
            related_source_key="snaptrade:b:twin",
        )
        world.repo.add_review_item(it)
        assert tuple(world.repo.list_review_items(world.owner)) == (it,)
        d1 = decision(world, rec.source_key, item=it.id)
        world.repo.append_decision(d1)
        world.repo.resolve_review_item(world.owner, it.id, d1.id)
        got = world.repo.list_review_items(world.owner)[0]
        assert (got.status, got.resolved_by_decision_id) == ("resolved", d1.id)
        assert tuple(world.repo.list_review_items(world.other_owner)) == ()

    def test_resolve_unknown_or_foreign_item_is_refused(self, world: World):
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        it = item(world, rec.source_key)
        world.repo.add_review_item(it)
        d1 = decision(world, rec.source_key)
        world.repo.append_decision(d1)
        for owner, item_id in ((world.owner, uid()), (world.other_owner, it.id)):
            with pytest.raises(m.MappingError) as info:
                world.repo.resolve_review_item(owner, item_id, d1.id)
            assert info.value.reason == "review_item_not_found"

    def test_resolved_item_cannot_be_reopened_or_repointed(self, world: World):
        rec = disc(world, "p1")
        world.repo.add_discovery(world.owner, rec)
        it = item(world, rec.source_key)
        world.repo.add_review_item(it)
        d1 = decision(world, rec.source_key, item=it.id)
        d2 = decision(world, rec.source_key, at=T1)
        world.repo.append_decision(d1)
        world.repo.append_decision(d2)
        world.repo.resolve_review_item(world.owner, it.id, d1.id)
        with pytest.raises(m.MappingError) as info:
            world.repo.resolve_review_item(world.owner, it.id, d2.id)
        assert info.value.reason == "review_item_resolved"
        got = world.repo.list_review_items(world.owner)[0]
        assert (got.status, got.resolved_by_decision_id) == ("resolved", d1.id)

    # ---- unit of work ----------------------------------------------------

    def test_transaction_rolls_back_every_write(self, world: World):
        rec = disc(world, "p1")
        acct = account(world)
        with pytest.raises(RuntimeError), world.repo.transaction():
            world.repo.lock_owner(world.owner)
            world.repo.add_account(acct)
            world.repo.add_discovery(world.owner, rec)
            world.repo.add_review_item(item(world, rec.source_key))
            raise RuntimeError("simulated failure")
        assert tuple(world.repo.list_accounts(world.owner)) == ()
        assert tuple(world.repo.list_discoveries(world.owner)) == ()
        assert tuple(world.repo.list_review_items(world.owner)) == ()

    def test_transaction_commits_and_reads_its_own_writes(self, world: World):
        acct = account(world)
        with world.repo.transaction():
            world.repo.lock_owner(world.owner)
            world.repo.add_account(acct)
            assert acct in world.repo.list_accounts(world.owner)
        assert tuple(world.repo.list_accounts(world.owner)) == (acct,)

    # ---- the engine over this repository ---------------------------------

    def test_engine_discovers_excluded_and_include_new_links(self, world: World):
        eng = engine(world)
        rec = disc(world, "p1", ref=DIGEST_A)
        result = eng.discover(world.owner, [rec], now=T0)
        assert len(result.new_review_items) == 1
        assert eng.link_state(world.owner, rec.source_key) == "excluded"
        d = ask(world, rec.source_key, "include_new")
        assert eng.link_state(world.owner, rec.source_key) == "included"
        assert eng.included_account_ids(world.owner) == {d.target_account_id}
        assert eng.decisions(world.owner) == (d,)
        assert eng.review_item_for(world.owner, rec.source_key).status == "resolved"
        assert eng.open_review_items(world.owner) == ()

    def test_engine_rejection_and_rediscovery_are_idempotent(self, world: World):
        eng = engine(world)
        bad = disc(world, "p9", inst="Other Broker")
        for _ in range(2):
            eng.discover(world.owner, [disc(world, "p1"), bad], now=T0)
        assert len(eng.discoveries(world.owner)) == 1
        assert len(world.repo.list_rejections(world.owner)) == 1
        assert len(eng.open_review_items(world.owner)) == 1
        assert eng.link_state(world.owner, bad.source_key) == "rejected"

    def test_engine_remap_keeps_history(self, world: World):
        eng = engine(world)
        rec = disc(world, "p1")
        eng.discover(world.owner, [rec], now=T0)
        ask(world, rec.source_key, "include_new", at=T0)
        ask(world, rec.source_key, "exclude", at=T1)
        links = [lk for lk in eng.links(world.owner) if lk.source_key == rec.source_key]
        assert [lk.link_state for lk in links] == ["included", "excluded"]
        assert links[0].effective_to == T1 and links[1].effective_to is None
        assert eng.link_state(world.owner, rec.source_key) == "excluded"
        assert len(eng.decisions(world.owner)) == 2

    def test_engine_joint_duplicate_resolves_to_one_account(self, world: World):
        eng = engine(world)
        a = disc(world, "p1", conn="conn-1", ref=DIGEST_A)
        b = disc(world, "p2", conn="conn-2", ref=DIGEST_A)
        eng.discover(world.owner, [a, b], now=T0)
        first = ask(world, a.source_key, "include_new")
        with pytest.raises(m.MappingError) as info:
            ask(world, b.source_key, "include_new")
        assert info.value.reason == "duplicate_requires_existing_account"
        ask(world, b.source_key, "map_existing", target=first.target_account_id)
        assert eng.included_account_ids(world.owner) == {first.target_account_id}
        assert len(eng.accounts(world.owner)) == 1

    def test_engine_continuity_supersedes_predecessor(self, world: World):
        eng = engine(world)
        old = disc(world, "old", ref=DIGEST_A)
        eng.discover(world.owner, [old], now=T0)
        first = ask(world, old.source_key, "include_new", at=T0)
        new = disc(world, "new", ref=DIGEST_A)
        eng.discover(world.owner, [new], now=T1)
        it = eng.review_item_for(world.owner, new.source_key)
        assert it.kind == "continuity"
        ask(world, new.source_key, "confirm_continuity", first.target_account_id, T2)
        assert eng.link_state(world.owner, old.source_key) == "superseded"
        assert eng.link_state(world.owner, new.source_key) == "included"
        assert eng.included_account_ids(world.owner) == {first.target_account_id}

    def test_refused_decision_writes_nothing(self, world: World):
        eng = engine(world)
        rec = disc(world, "p1")
        eng.discover(world.owner, [rec], now=T0)
        with pytest.raises(m.MappingError):
            ask(world, rec.source_key, "map_existing", target=uid())
        assert eng.decisions(world.owner) == ()
        assert eng.links(world.owner) == ()
        assert len(eng.open_review_items(world.owner)) == 1

    def test_engine_is_owner_scoped(self, world: World):
        eng = engine(world)
        rec = disc(world, "p1")
        eng.discover(world.owner, [rec], now=T0)
        with pytest.raises(m.MappingError) as info:
            eng.decide(
                m.DecisionRequest(
                    owner_id=world.other_owner,
                    source_key=rec.source_key,
                    action="exclude",
                    decided_by="owner",
                ),
                now=T0,
            )
        assert info.value.reason == "source_not_discovered"

    def test_concurrent_decisions_on_one_account_are_serialized(self, world: World):
        """Two decisions racing on one account: both apply, one after the other.

        The first decision holds the owner's lock while it pauses before writing
        its link; the second starts during the pause. Without the locking read
        the second sees no open link, inserts its own and one of them fails on
        the single-open-link rule (or both stay open).
        """
        repo = world.repo
        rec = disc(world, "p1")
        engine(world).discover(world.owner, [rec], now=T0)
        locked, finished = threading.Event(), []
        errors: list[BaseException] = []
        real_add_link = repo.add_link
        first_thread: list[int] = []

        def slow_add_link(lk):
            if threading.get_ident() in first_thread:
                time.sleep(1.0)
            real_add_link(lk)

        real_lock = repo.lock_owner

        def signalling_lock(owner_id):
            real_lock(owner_id)
            if threading.get_ident() in first_thread:
                locked.set()

        repo.add_link = slow_add_link  # type: ignore[method-assign]
        repo.lock_owner = signalling_lock  # type: ignore[method-assign]

        def run(action: str, first: bool) -> None:
            if first:
                first_thread.append(threading.get_ident())
            try:
                ask(world, rec.source_key, action, at=T1 if first else T2)
                finished.append(action)
            except (
                BaseException
            ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                errors.append(exc)

        a = threading.Thread(target=run, args=("include_new", True))
        a.start()
        assert locked.wait(10)
        b = threading.Thread(target=run, args=("exclude", False))
        b.start()
        a.join(20)
        b.join(20)
        assert errors == []
        assert finished == ["include_new", "exclude"]
        links = engine(world).links(world.owner)
        assert [lk.effective_to is None for lk in links] == [False, True]
        assert engine(world).link_state(world.owner, rec.source_key) == "excluded"

    def test_concurrent_first_discovery_opens_one_review_item(self, world: World):
        """Two first passes for an owner with no discoveries yet race.

        The first takes the owner lock, reads (nothing known yet) and pauses
        before its first write; the second starts during the pause. Without a
        lock that holds when the owner has no discovery rows, the second also
        reads nothing, commits its item, and the first then opens a duplicate.
        """
        repo = world.repo
        rec = disc(world, "p1")
        locked = threading.Event()
        first_thread: list[int] = []
        errors: list[BaseException] = []
        real_add = repo.add_discovery

        def pausing_add(owner_id, found):
            if threading.get_ident() in first_thread and not locked.is_set():
                locked.set()  # lock held, reads done, nothing written yet
                time.sleep(1.0)
            real_add(owner_id, found)

        repo.add_discovery = pausing_add  # type: ignore[method-assign]

        def run(first: bool) -> None:
            if first:
                first_thread.append(threading.get_ident())
            try:
                engine(world).discover(world.owner, [rec], now=T0)
            except (
                BaseException
            ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                errors.append(exc)

        a = threading.Thread(target=run, args=(True,))
        a.start()
        assert locked.wait(10)
        b = threading.Thread(target=run, args=(False,))
        b.start()
        a.join(20)
        b.join(20)
        assert errors == []
        assert len(repo.list_review_items(world.owner)) == 1
        assert len(repo.list_discoveries(world.owner)) == 1

"""Account discovery and owner-reviewed mapping engine (FS-016, #1557)."""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import hmac
import itertools
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import mapping as m
from portfolio_utils.snaptrade_normalize.accounts import normalize_accounts

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER, load_fixture

OWNER = "owner-1"
OTHER_OWNER = "owner-2"
HOUSEHOLD = "hh-1"
B1 = "binding-1"
CANARY_INST = "CANARY Brokerage (synthetic)"
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 18, tzinfo=timezone.utc)

ACC_101 = "00000000-0000-4000-8000-000000000101"
ACC_102 = "00000000-0000-4000-8000-000000000102"
ACC_103 = "00000000-0000-4000-8000-000000000103"
ACC_104 = "00000000-0000-4000-8000-000000000104"


class _SyntheticKey:
    """Test-only HMAC key provider (synthetic bytes, never a real key)."""

    def __init__(self, key: bytes = b"synthetic-test-key-0123456789abcdef") -> None:
        self._key = key

    def ref_hmac_key(self) -> bytes:
        return self._key


KEY = _SyntheticKey()


def _ids():
    counter = itertools.count(1)
    return lambda: f"id-{next(counter):04d}"


@pytest.fixture
def repo():
    """Empty in-memory repository."""
    return m.InMemoryMappingRepository()


@pytest.fixture
def engine(repo):
    """Engine allowing only the synthetic broker (stands in for Fidelity)."""
    return m.MappingEngine(
        repo,
        allowed_institutions=(CANARY_INST,),
        id_factory=_ids(),
        default_household_id=HOUSEHOLD,
    )


@pytest.fixture
def normalized():
    """Return normalized synthetic accounts (FS-014)."""
    return normalize_accounts(load_fixture("accounts/accounts_list.json")).accounts


def _discover(engine, normalized, binding=B1, now=NOW, owner=OWNER):
    recs = [
        m.DiscoveredAccount.from_normalized(a, binding_id=binding, ref_key=KEY)
        for a in normalized
    ]
    return engine.discover(owner, recs, now=now)


def _disc(
    pid,
    *,
    binding=B1,
    conn="conn-1",
    inst=CANARY_INST,
    rtype="Individual",
    masked="****1234",
    opening=None,
    inst_ref=None,
):
    return m.DiscoveredAccount(
        binding_id=binding,
        provider_account_id=pid,
        connection_id=conn,
        institution_name=inst,
        masked_number=masked,
        account_type=rtype,
        category="INVESTMENT",
        status="open",
        opening_date=opening,
        institution_ref=inst_ref,
        currency="USD",
    )


def _owner_decision(engine, item_or_key, action, target=None, now=NOW, owner=OWNER):
    key = item_or_key.source_key if hasattr(item_or_key, "source_key") else item_or_key
    return engine.decide(
        m.DecisionRequest(
            owner_id=owner,
            source_key=key,
            action=action,
            decided_by="owner",
            target_account_id=target,
        ),
        now=now,
    )


# -- discovery: default excluded, unrelated brokers rejected -------------------


def test_new_accounts_default_excluded(engine, normalized):
    """Every newly discovered account is excluded until the owner decides."""
    res = _discover(engine, normalized)
    assert res.accepted
    for rec in res.accepted:
        assert engine.link_state(OWNER, rec.source_key) == "excluded"
    assert engine.included_account_ids(OWNER) == frozenset()


def test_every_new_account_needs_a_review_item(engine, normalized):
    """Each accepted account requires mapping or exclusion (one open item)."""
    res = _discover(engine, normalized)
    keys = {i.source_key for i in engine.open_review_items(OWNER)}
    assert keys == {r.source_key for r in res.accepted}


def test_unrelated_broker_rejected_with_reason(engine, normalized):
    """A non-allowed institution is rejected, never stored or linked."""
    res = _discover(engine, normalized)
    rejected = {r.source_key: r.reason for r in res.rejected}
    key = f"snaptrade:{B1}:{ACC_104}"
    assert rejected == {key: "institution_not_allowed"}
    assert engine.link_state(OWNER, key) == "rejected"
    assert key not in {i.source_key for i in engine.open_review_items(OWNER)}


def test_missing_institution_rejected(engine):
    """No institution name means no proof of scope: rejected."""
    res = engine.discover(OWNER, [_disc("p1", inst=None)], now=NOW)
    assert [r.reason for r in res.rejected] == ["institution_missing"]


def test_default_allowlist_is_fidelity_only(repo):
    """Without configuration only Fidelity is accepted."""
    eng = m.MappingEngine(repo, id_factory=_ids())
    res = eng.discover(
        OWNER,
        [
            _disc("p1", inst="Fidelity"),
            _disc("p2", inst="Fidelity Investments"),
            _disc("p3", inst="Other Bank"),
        ],
        now=NOW,
    )
    assert sorted(r.provider_account_id for r in res.accepted) == ["p1", "p2"]
    assert [r.reason for r in res.rejected] == ["institution_not_allowed"]


def test_rediscovery_is_idempotent(engine, normalized):
    """Seeing the same accounts again creates no new items or decisions."""
    _discover(engine, normalized)
    n_items = len(engine.open_review_items(OWNER))
    res = _discover(engine, normalized, now=LATER)
    assert res.new_review_items == ()
    assert len(engine.open_review_items(OWNER)) == n_items


def test_owner_scoped(engine, normalized):
    """Another owner sees nothing of this owner's discoveries."""
    _discover(engine, normalized)
    assert engine.open_review_items(OTHER_OWNER) == ()
    assert engine.link_state(OTHER_OWNER, f"snaptrade:{B1}:{ACC_101}") == "unknown"


# -- suggestions: evidence only, never a merge ---------------------------------


def _seed_account(engine, *, rtype="Individual", masked="****9999", opening=None):
    return engine.register_existing_account(
        m.CanonicalAccount(
            id="acct-csv",
            owner_id=OWNER,
            household_id=HOUSEHOLD,
            account_kind="investment",
            institution=CANARY_INST,
            account_type=rtype,
            masked_label=f"Brokerage {masked}",
            base_currency="USD",
            opening_date=opening,
        )
    )


def test_last_four_match_is_weak_and_never_merges(engine, normalized):
    """Same masked suffix + institution + type: suggested, still excluded."""
    _seed_account(engine)
    _discover(engine, normalized)
    key = f"snaptrade:{B1}:{ACC_101}"
    item = engine.review_item_for(OWNER, key)
    assert item.kind == "joint_duplicate"  # 101 has a twin via conn 202
    (sug,) = [s for s in item.suggestions if s.account_id == "acct-csv"]
    ev = {e.field: e for e in sug.evidence}
    assert ev["masked_suffix"].strength == "weak"
    assert ev["masked_suffix"].matched is True
    assert ev["institution"].matched is True
    assert ev["account_type"].matched is True
    assert ev["opening_date"].matched is None  # unknown stays unknown
    assert engine.link_state(OWNER, key) == "excluded"
    assert engine.included_account_ids(OWNER) == frozenset()
    assert engine.decisions(OWNER) == ()


def test_masked_suffix_never_stronger_than_weak():
    """The strength table pins last four (and label) to weak evidence."""
    assert m.EVIDENCE_STRENGTH["masked_suffix"] == "weak"
    assert "label" not in m.EVIDENCE_STRENGTH or m.EVIDENCE_STRENGTH["label"] == "weak"


def test_suggestion_has_no_merge_flag(engine, normalized):
    """Suggestions carry evidence only; nothing can be auto-applied."""
    _seed_account(engine)
    _discover(engine, normalized)
    item = engine.review_item_for(OWNER, f"snaptrade:{B1}:{ACC_101}")
    for sug in item.suggestions:
        assert sug.auto_apply is False


def test_different_institution_not_suggested(engine):
    """A canonical account at another institution is never a candidate."""
    engine.register_existing_account(
        m.CanonicalAccount(
            id="acct-other",
            owner_id=OWNER,
            household_id=HOUSEHOLD,
            account_kind="investment",
            institution="Other Bank",
            account_type="Individual",
            masked_label="Other ****1234",
            base_currency="USD",
        )
    )
    engine.discover(OWNER, [_disc("p1")], now=NOW)
    item = engine.review_item_for(OWNER, f"snaptrade:{B1}:p1")
    assert item.suggestions == ()


def test_evidence_is_structured_and_masked(engine, normalized):
    """Evidence holds field names and booleans, never raw values."""
    _seed_account(engine)
    _discover(engine, normalized)
    text = repr(engine.open_review_items(OWNER)) + repr(engine.discoveries(OWNER))
    assert CANARY_ACCOUNT_NUMBER not in text
    assert "INST-0001" not in text
    assert "CANARY Individual" not in text  # provider names may carry PII


# -- decisions: the only way to include or merge --------------------------------


def test_owner_map_existing_includes_and_records_decision(engine, normalized):
    """Explicit owner decision maps the remote account; history appended."""
    _seed_account(engine)
    _discover(engine, normalized)
    key = f"snaptrade:{B1}:{ACC_101}"
    dec = _owner_decision(engine, key, "map_existing", target="acct-csv")
    assert dec.decided_by == "owner"
    assert engine.link_state(OWNER, key) == "included"
    assert engine.included_account_ids(OWNER) == frozenset({"acct-csv"})
    assert engine.review_item_for(OWNER, key).status == "resolved"
    assert [d.id for d in engine.decisions(OWNER)] == [dec.id]
    (link,) = [lk for lk in engine.links(OWNER) if lk.source_key == key]
    assert link.decision_id == dec.id


def test_non_owner_decision_refused(engine, normalized):
    """Only decided_by='owner' can include or merge."""
    _seed_account(engine)
    _discover(engine, normalized)
    key = f"snaptrade:{B1}:{ACC_101}"
    for actor in ("system", "auto_policy", "ai", ""):
        with pytest.raises(m.MappingError) as exc:
            engine.decide(
                m.DecisionRequest(OWNER, key, "map_existing", actor, "acct-csv"),
                now=NOW,
            )
        assert exc.value.reason == "owner_decision_required"
    assert engine.link_state(OWNER, key) == "excluded"
    assert engine.decisions(OWNER) == ()


def test_cross_owner_target_refused(engine, normalized):
    """A decision cannot attach to another owner's canonical account."""
    _discover(engine, normalized)
    engine.register_existing_account(
        m.CanonicalAccount(
            id="foreign",
            owner_id=OTHER_OWNER,
            household_id="hh-2",
            account_kind="investment",
            institution=CANARY_INST,
            account_type="Individual",
            masked_label="X ****9999",
            base_currency="USD",
        )
    )
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, f"snaptrade:{B1}:{ACC_101}", "map_existing", "foreign")
    assert exc.value.reason == "target_account_not_found"


def test_rejected_source_cannot_be_included(engine, normalized):
    """An out-of-scope broker cannot be mapped by decision either."""
    _discover(engine, normalized)
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, f"snaptrade:{B1}:{ACC_104}", "include_new")
    assert exc.value.reason == "source_rejected"


def test_include_new_creates_masked_canonical_account(engine, normalized):
    """include_new creates one canonical account with a masked label."""
    _discover(engine, normalized)
    key = f"snaptrade:{B1}:{ACC_101}"
    _owner_decision(engine, key, "include_new")
    (acct,) = engine.accounts(OWNER)
    assert sum(ch.isdigit() for ch in acct.masked_label) <= 4
    assert acct.institution == CANARY_INST
    assert acct.household_id == HOUSEHOLD
    assert engine.link_state(OWNER, key) == "included"


def test_masked_labels_unique_without_extra_digits(engine):
    """Colliding masked labels are disambiguated without adding digits."""
    recs = [_disc(p, masked="****9999") for p in ("p1", "p2", "p3")]
    engine.discover(OWNER, recs, now=NOW)
    for rec in recs:
        _owner_decision(engine, rec, "include_new")
    labels = [a.masked_label for a in engine.accounts(OWNER)]
    assert len(set(labels)) == len(labels) == 3
    assert all(sum(ch.isdigit() for ch in lb) <= 4 for lb in labels)


def test_exclude_decision_recorded_and_remap_keeps_history(engine, normalized):
    """Exclude then include: both decisions kept, old link closed not deleted."""
    _seed_account(engine)
    _discover(engine, normalized)
    key = f"snaptrade:{B1}:{ACC_101}"
    d1 = _owner_decision(engine, key, "map_existing", "acct-csv")
    d2 = _owner_decision(engine, key, "exclude", now=LATER)
    assert engine.link_state(OWNER, key) == "excluded"
    assert [d.id for d in engine.decisions(OWNER)] == [d1.id, d2.id]
    hist = [lk for lk in engine.links(OWNER) if lk.source_key == key]
    assert [lk.link_state for lk in hist] == ["included", "excluded"]
    assert hist[0].effective_to == LATER
    assert hist[1].effective_to is None
    assert engine.included_account_ids(OWNER) == frozenset()


def test_decisions_are_append_only(repo):
    """The repository exposes no way to update or delete a decision."""
    names = {n for n in dir(m.MappingRepository) if not n.startswith("_")}
    assert not {
        n for n in names if "decision" in n and not n.startswith(("append", "list"))
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        m.MappingDecision(
            id="x",
            owner_id=OWNER,
            source_key="k",
            action="exclude",
            decided_by="owner",
            decided_at=NOW,
            target_account_id=None,
            review_item_id=None,
            evidence=(),
        ).action = "include_new"


def test_decision_snapshot_keeps_evidence(engine, normalized):
    """The decision record keeps the evidence the owner saw."""
    _seed_account(engine)
    _discover(engine, normalized)
    dec = _owner_decision(
        engine, f"snaptrade:{B1}:{ACC_101}", "map_existing", "acct-csv"
    )
    assert {e.field for e in dec.evidence} >= {"institution", "masked_suffix"}


# -- joint / duplicate connections ---------------------------------------------


def test_joint_duplicate_creates_review_and_resolves_to_one_account(engine, normalized):
    """Same institution ref across connections: one canonical account."""
    _discover(engine, normalized)
    k101 = f"snaptrade:{B1}:{ACC_101}"
    k103 = f"snaptrade:{B1}:{ACC_103}"
    i101 = engine.review_item_for(OWNER, k101)
    i103 = engine.review_item_for(OWNER, k103)
    assert (i101.kind, i103.kind) == ("joint_duplicate", "joint_duplicate")
    assert i101.related_source_key == k103
    assert i103.related_source_key == k101
    assert engine.review_item_for(OWNER, f"snaptrade:{B1}:{ACC_102}").kind == (
        "mapping_required"
    )
    _owner_decision(engine, k101, "include_new")
    (acct,) = engine.accounts(OWNER)
    _owner_decision(engine, k103, "map_existing", acct.id)
    assert engine.included_account_ids(OWNER) == frozenset({acct.id})
    assert len(engine.accounts(OWNER)) == 1


def test_joint_duplicate_never_auto_merged(engine, normalized):
    """Duplicate detection alone includes nothing."""
    _discover(engine, normalized)
    assert engine.accounts(OWNER) == ()
    assert engine.decisions(OWNER) == ()


def test_second_include_new_for_known_duplicate_refused(engine, normalized):
    """A known joint duplicate cannot become a second canonical account."""
    _discover(engine, normalized)
    _owner_decision(engine, f"snaptrade:{B1}:{ACC_101}", "include_new")
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, f"snaptrade:{B1}:{ACC_103}", "include_new")
    assert exc.value.reason == "duplicate_requires_existing_account"


# -- reconnect continuity ------------------------------------------------------


def test_reconnect_new_remote_id_creates_continuity_item(engine):
    """A new remote id after reconnect: continuity review, not a new account."""
    old = _disc("old-remote", conn="conn-1", opening=date(2019, 5, 1))
    engine.discover(OWNER, [old], now=NOW)
    _owner_decision(engine, old, "include_new")
    (acct,) = engine.accounts(OWNER)
    new = _disc("new-remote", conn="conn-2", opening=date(2019, 5, 1))
    res = engine.discover(OWNER, [new], now=LATER)
    (item,) = res.new_review_items
    assert item.kind == "continuity"
    assert item.predecessor_source_key == old.source_key
    assert [s.account_id for s in item.suggestions][0] == acct.id
    assert engine.accounts(OWNER) == (acct,)
    assert engine.link_state(OWNER, new.source_key) == "excluded"


def test_confirm_continuity_supersedes_predecessor(engine):
    """Owner confirms continuity: same account, old link superseded."""
    old = _disc("old-remote", conn="conn-1", opening=date(2019, 5, 1))
    engine.discover(OWNER, [old], now=NOW)
    _owner_decision(engine, old, "include_new")
    (acct,) = engine.accounts(OWNER)
    new = _disc("new-remote", conn="conn-2", opening=date(2019, 5, 1))
    engine.discover(OWNER, [new], now=LATER)
    _owner_decision(engine, new, "confirm_continuity", acct.id, now=LATER)
    assert engine.link_state(OWNER, new.source_key) == "included"
    assert engine.link_state(OWNER, old.source_key) == "superseded"
    assert engine.included_account_ids(OWNER) == frozenset({acct.id})
    assert len(engine.accounts(OWNER)) == 1
    assert len(engine.decisions(OWNER)) == 2


def test_confirm_continuity_requires_continuity_item(engine, normalized):
    """confirm_continuity is only valid on a continuity review item."""
    _seed_account(engine)
    _discover(engine, normalized)
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(
            engine, f"snaptrade:{B1}:{ACC_101}", "confirm_continuity", "acct-csv"
        )
    assert exc.value.reason == "not_a_continuity_item"


def test_last_four_alone_does_not_make_continuity(engine):
    """A vanished account with only the same last four is not continuity."""
    old = _disc("old-remote", rtype="Individual", masked="****1234")
    engine.discover(OWNER, [old], now=NOW)
    _owner_decision(engine, old, "include_new")
    new = _disc("new-remote", conn="conn-2", rtype="Roth IRA", masked="****1234")
    res = engine.discover(OWNER, [new], now=LATER)
    (item,) = res.new_review_items
    assert item.kind == "mapping_required"


# -- errors, logging, import boundary ------------------------------------------


def test_errors_carry_reason_codes_only(engine, normalized):
    """MappingError text is a reason code; no identifiers or values."""
    _discover(engine, normalized)
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(
            engine, "snaptrade:binding-1:CANARY-ACCT-0000-9999", "include_new"
        )
    assert str(exc.value) == "source_not_discovered"
    assert CANARY_ACCOUNT_NUMBER not in str(exc.value)


def test_unknown_action_refused(engine, normalized):
    """Unknown actions are rejected."""
    _discover(engine, normalized)
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, f"snaptrade:{B1}:{ACC_101}", "merge_by_label")
    assert exc.value.reason == "unknown_action"


def test_logs_carry_counts_only(engine, normalized, caplog):
    """Discovery logs never carry account numbers, refs or names."""
    caplog.set_level("DEBUG")
    _discover(engine, normalized)
    for bad in (CANARY_ACCOUNT_NUMBER, "INST-0001", "CANARY Individual", ACC_101):
        assert bad not in caplog.text


def test_mapping_does_not_import_snaptrade_adapter():
    """portfolio_db.mapping never imports the snaptrade package."""
    src = Path(m.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            assert "snaptrade" not in (node.module or "")
        elif isinstance(node, ast.Import):
            assert all("snaptrade" not in a.name for a in node.names)


def test_from_normalized_masks_again():
    """Defense in depth: an unmasked number is masked on the way in."""

    @dataclasses.dataclass
    class _Fake:
        provider_account_id: str = "p"
        connection_id: str | None = "c"
        institution_name: str | None = "Fidelity"
        number_masked: str = "123456789"
        raw_type: str | None = "Individual"
        category: str | None = None
        status: str | None = None
        institution_account_id: str | None = None

    rec = m.DiscoveredAccount.from_normalized(_Fake(), binding_id=B1, ref_key=KEY)
    assert sum(ch.isdigit() for ch in rec.masked_number) <= 4
    assert "123456789" not in repr(rec)


# -- review fixes: twin identity, continuity target, keyed digest, atomicity ----


def _register(engine, acct_id, masked):
    return engine.register_existing_account(
        m.CanonicalAccount(
            id=acct_id,
            owner_id=OWNER,
            household_id=HOUSEHOLD,
            account_kind="investment",
            institution=CANARY_INST,
            account_type="Individual",
            masked_label=f"Brokerage {masked}",
            base_currency="USD",
        )
    )


def _twins(engine):
    a = _disc("twin-a", conn="conn-1", inst_ref="d" * 64)
    b = _disc("twin-b", conn="conn-2", inst_ref="d" * 64)
    engine.discover(OWNER, [a, b], now=NOW)
    return a, b


def test_twin_cannot_map_to_a_different_account(engine):
    """Joint twins A->X then B->Y would double count: B->Y is refused."""
    _register(engine, "acct-x", "****1111")
    _register(engine, "acct-y", "****2222")
    a, b = _twins(engine)
    assert engine.review_item_for(OWNER, b.source_key).kind == "joint_duplicate"
    _owner_decision(engine, a, "map_existing", "acct-x")
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, b, "map_existing", "acct-y", now=LATER)
    assert exc.value.reason == "duplicate_requires_same_account"
    assert engine.link_state(OWNER, b.source_key) == "excluded"
    assert engine.included_account_ids(OWNER) == frozenset({"acct-x"})
    assert len(engine.decisions(OWNER)) == 1


def test_twin_may_map_to_same_account_or_stay_excluded(engine):
    """The included twin's account (or exclusion) remains allowed."""
    _register(engine, "acct-x", "****1111")
    a, b = _twins(engine)
    _owner_decision(engine, a, "map_existing", "acct-x")
    _owner_decision(engine, b, "exclude", now=LATER)
    _owner_decision(engine, b, "map_existing", "acct-x", now=LATER)
    assert engine.link_state(OWNER, b.source_key) == "included"
    assert engine.included_account_ids(OWNER) == frozenset({"acct-x"})


def _continuity(engine):
    old = _disc("old-remote", conn="conn-1", opening=date(2019, 5, 1))
    engine.discover(OWNER, [old], now=NOW)
    _owner_decision(engine, old, "include_new")
    (acct,) = engine.accounts(OWNER)
    new = _disc("new-remote", conn="conn-2", opening=date(2019, 5, 1))
    engine.discover(OWNER, [new], now=LATER)
    return old, new, acct


def test_confirm_continuity_target_must_be_predecessor_account(engine):
    """Continuity cannot silently move the account to another target."""
    old, new, acct = _continuity(engine)
    _register(engine, "acct-other", "****7777")
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, new, "confirm_continuity", "acct-other", now=LATER)
    assert exc.value.reason == "continuity_target_mismatch"
    assert engine.link_state(OWNER, old.source_key) == "included"
    assert engine.link_state(OWNER, new.source_key) == "excluded"
    assert engine.included_account_ids(OWNER) == frozenset({acct.id})


def test_confirm_continuity_requires_included_predecessor(engine):
    """No open included predecessor link: nothing to continue."""
    old, new, acct = _continuity(engine)
    _owner_decision(engine, old, "exclude", now=LATER)
    with pytest.raises(m.MappingError) as exc:
        _owner_decision(engine, new, "confirm_continuity", acct.id, now=LATER)
    assert exc.value.reason == "predecessor_not_included"


def test_ref_digest_is_keyed_hmac_not_plain_sha256():
    """R6: the reference digest is HMAC-SHA-256 under a local key."""
    payload = b"canary brokerage (synthetic)\x1fINST-0001"
    got = m.ref_digest(CANARY_INST, "INST-0001", key=KEY)
    assert got == hmac.new(KEY.ref_hmac_key(), payload, hashlib.sha256).hexdigest()
    assert got != hashlib.sha256(payload).hexdigest()
    other = m.ref_digest(CANARY_INST, "INST-0001", key=_SyntheticKey(b"k" * 32))
    assert other != got
    assert m.ref_digest(CANARY_INST, None, key=KEY) is None


def test_ref_digest_requires_a_supplied_key():
    """No default key in code: a key provider is mandatory and non-trivial."""
    with pytest.raises(TypeError):
        m.ref_digest(CANARY_INST, "INST-0001")  # pylint: disable=missing-kwoa
    for bad in (b"", b"short"):
        with pytest.raises(m.MappingError) as exc:
            m.ref_digest(CANARY_INST, "INST-0001", key=_SyntheticKey(bad))
        assert exc.value.reason == "ref_key_invalid"


def test_ref_comparisons_use_constant_time_compare(monkeypatch, engine):
    """Digest comparisons go through hmac.compare_digest."""
    calls = []
    real = m.hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(m.hmac, "compare_digest", spy)
    _twins(engine)
    assert calls


class _FailingRepo(m.InMemoryMappingRepository):
    """Fails on the last write of a decision (review item resolution)."""

    fail = False

    def resolve_review_item(self, owner_id, item_id, decision_id):
        if self.fail:
            raise RuntimeError("simulated storage failure")
        super().resolve_review_item(owner_id, item_id, decision_id)


def test_decide_is_atomic_on_mid_write_failure():
    """A failure mid-decide leaves no account, decision or link behind."""
    repo = _FailingRepo()
    eng = m.MappingEngine(
        repo,
        allowed_institutions=(CANARY_INST,),
        id_factory=_ids(),
        default_household_id=HOUSEHOLD,
    )
    rec = _disc("p1")
    eng.discover(OWNER, [rec], now=NOW)
    before = (eng.accounts(OWNER), eng.decisions(OWNER), eng.links(OWNER))
    repo.fail = True
    with pytest.raises(RuntimeError):
        _owner_decision(eng, rec, "include_new")
    assert (eng.accounts(OWNER), eng.decisions(OWNER), eng.links(OWNER)) == before
    assert eng.review_item_for(OWNER, rec.source_key).status == "open"


def test_repository_protocol_has_transaction():
    """The persistence seam exposes a unit of work."""
    assert callable(getattr(m.MappingRepository, "transaction", None))


@pytest.mark.parametrize(
    "bad", ["INST-0001", "D" * 64, "d" * 63, "d" * 65, "g" * 64, "", "****1234"]
)
def test_institution_ref_must_be_a_hex_digest(bad):
    """Only a lowercase HMAC-SHA-256 hex digest may be kept (never a raw ref)."""
    with pytest.raises(m.MappingError) as info:
        _disc("p1", inst_ref=bad)
    assert info.value.reason == "institution_ref_invalid"
    assert bad not in str(info.value) or not bad


def test_institution_ref_accepts_a_digest_or_none():
    """A lowercase hex digest or None is kept as is."""
    assert _disc("p1", inst_ref="0f" * 32).institution_ref == "0f" * 32
    assert _disc("p1").institution_ref is None

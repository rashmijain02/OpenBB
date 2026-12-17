"""Account normalizer (FS-014, #1555)."""

import copy

import pytest
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.accounts import normalize_accounts

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER, CANARY_AMOUNT


@pytest.fixture
def raw(fixture_loader):
    """Raw."""
    return fixture_loader("accounts/accounts_list.json")


def test_five_accounts_sorted_and_versioned(raw):
    """Five accounts sorted and versioned."""
    res = normalize_accounts(raw)
    assert len(res.accounts) == 5
    ids = [a.provider_account_id for a in res.accounts]
    assert ids == sorted(ids)
    assert res.normalizer_version == t.NORMALIZER_VERSION


def test_number_masked_everywhere(raw):
    """Number masked everywhere."""
    res = normalize_accounts(raw)
    first = res.accounts[0]
    assert first.number_masked == "****9999"
    text = repr(res) + str(res.accounts) + res.content_hash
    assert CANARY_ACCOUNT_NUMBER not in text
    assert "0000-9999" not in text
    assert "INST-0001" not in text
    assert CANARY_AMOUNT not in text
    assert CANARY_ACCOUNT_NUMBER not in str(res.canonical())


def test_colliding_last_four_not_merged(raw):
    """Colliding last four not merged."""
    res = normalize_accounts(raw)
    same = [a for a in res.accounts if a.number_masked == "****9999"]
    assert len(same) == 3
    assert len({(a.connection_id, a.provider_account_id) for a in same}) == 3


def test_joint_duplicate_across_connections_noted(raw):
    """Joint duplicate across connections noted."""
    res = normalize_accounts(raw)
    codes = {(n.code, n.subject) for n in res.notes}
    assert (
        t.NOTE_POSSIBLE_DUPLICATE_ACCOUNT,
        "00000000-0000-4000-8000-000000000103",
    ) in codes
    assert len(res.accounts) == 5  # never auto-merged


def test_null_name_and_total_states(raw):
    """Null name and total states."""
    res = normalize_accounts(raw)
    acct = {a.provider_account_id[-3:]: a for a in res.accounts}
    assert acct["102"].name is None
    assert acct["102"].reported_total.state is t.FieldState.NULL
    assert acct["101"].reported_total.state is t.FieldState.VALUE
    assert acct["105"].reported_total.value == 0  # zero, not null
    assert acct["105"].reported_total.state is t.FieldState.VALUE


def test_total_key_missing_is_missing_state(raw):
    """Total key missing is missing state."""
    raw = copy.deepcopy(raw)
    del raw[0]["balance"]["total"]
    res = normalize_accounts(raw)
    first = [a for a in res.accounts if a.provider_account_id.endswith("101")][0]
    assert first.reported_total.state is t.FieldState.ABSENT


def test_sync_flags_and_notes(raw):
    """Sync flags and notes."""
    res = normalize_accounts(raw)
    acct = {a.provider_account_id[-3:]: a for a in res.accounts}
    assert acct["102"].holdings_initial_sync_completed is False
    assert acct["105"].holdings_unavailable is True
    assert acct["105"].status == "closed"
    codes = {(n.code, n.subject[-3:]) for n in res.notes if n.subject}
    assert (t.NOTE_INITIAL_SYNC_INCOMPLETE, "102") in codes
    assert (t.NOTE_HOLDINGS_UNAVAILABLE, "105") in codes


def test_empty_list_is_valid(fixture_loader):
    """Empty list is valid."""
    res = normalize_accounts(fixture_loader("accounts/accounts_empty_list.json"))
    assert res.accounts == ()


def test_hash_deterministic_and_order_independent(raw):
    """Hash deterministic and order independent."""
    a = normalize_accounts(raw)
    b = normalize_accounts(list(reversed(copy.deepcopy(raw))))
    assert a.content_hash == b.content_hash
    assert len(a.content_hash) == 64


def test_hash_changes_with_content(raw):
    """Hash changes with content."""
    changed = copy.deepcopy(raw)
    changed[0]["status"] = "closed"
    assert (
        normalize_accounts(raw).content_hash != normalize_accounts(changed).content_hash
    )


def test_hash_includes_normalizer_version(raw, monkeypatch):
    """Hash includes normalizer version."""
    h1 = normalize_accounts(raw).content_hash
    monkeypatch.setattr(t, "NORMALIZER_VERSION", "other")
    from portfolio_utils.snaptrade_normalize import _common

    monkeypatch.setattr(_common, "NORMALIZER_VERSION", "other")
    assert normalize_accounts(raw).content_hash != h1


def test_missing_id_rejected(raw):
    """Missing id rejected."""
    bad = copy.deepcopy(raw)
    del bad[0]["id"]
    with pytest.raises(t.NormalizationError):
        normalize_accounts(bad)


def test_not_a_list_rejected():
    """Not a list rejected."""
    with pytest.raises(t.NormalizationError):
        normalize_accounts({"id": "x"})


def test_duplicate_provider_account_id_flagged(raw):
    """Same provider id twice in a batch is a coverage note."""
    dup = copy.deepcopy(raw)
    dup.append(copy.deepcopy(dup[0]))
    res = normalize_accounts(dup)
    codes = [(n.code, n.subject) for n in res.notes]
    assert (t.NOTE_DUPLICATE_PROVIDER_ACCOUNT_ID, dup[0]["id"]) in codes
    assert not [
        n
        for n in normalize_accounts(raw).notes
        if n.code == "duplicate_provider_account_id"
    ]

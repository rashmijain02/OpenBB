"""FS-015 (#1556): activity normalizer tests, driven by the FS-006 fixtures."""

from __future__ import annotations

import copy
import itertools
import json
import random
from datetime import date
from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import (
    activities as act,
    activity_types as at,
)

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER, CANARY_AMOUNT, CANARY_SYMBOL

ACCT = CANARY_ACCOUNT_NUMBER
T = "transactions/"


def _pages(*names, loader):
    """Build fixture pages."""
    return [loader(f"{T}transactions_{n}.json") for n in names]


@pytest.fixture
def base_pages(fixture_loader):
    """Return base pages."""
    return _pages("page_1", "page_2", "page_3", loader=fixture_loader)


@pytest.fixture
def base(base_pages):
    """Return the base batch."""
    return act.normalize_activity_pages(base_pages, account_ref=ACCT)


def by_pid(batch, pid):
    """Find one activity by provider id."""
    found = [a for a in batch.activities if a.provider_activity_id == pid]
    assert len(found) == 1
    return found[0]


def raw(**over):
    """Build a raw synthetic record."""
    rec = {
        "transaction_id": "X-1",
        "type": "BUY",
        "date": "2026-03-06T00:00:00Z",
        "instrument": {"kind": "stock", "id": "i1", "symbol": "ZZZ"},
        "priced_in": {"kind": "cash", "code": "USD"},
        "amount": "-10.00",
        "price": "1",
        "units": "10",
        "fee": "0",
        "fx_rate": None,
    }
    rec.update(over)
    return rec


def one(rec, **kw):
    """Normalize a single record."""
    batch = act.normalize_activity_pages([{"data": [rec]}], account_ref="A-1", **kw)
    return batch.activities[0]


# ---- preservation and signs ------------------------------------------------


def test_counts_and_version(base):
    """Check counts and version."""
    assert len(base.activities) == 11
    assert base.normalizer_version == at.NORMALIZER_VERSION
    assert base.counts["new"] == 11


def test_buy_signs_preserved_and_fee_not_subtracted_again(base):
    """Check buy signs preserved and fee not subtracted again."""
    buy = by_pid(base, "CANARY-TX-0002")
    assert buy.kind == "buy"
    assert buy.original_type == "BUY"
    assert buy.cash_effect == Decimal("-1004.95")
    assert buy.quantity_effect == Decimal("10")
    assert buy.fee == Decimal("4.95")
    assert buy.cash_currency == "USD"
    assert not buy.review_flags


def test_sell_not_negated_twice(base):
    """Check sell not negated twice."""
    sell = by_pid(base, "CANARY-TX-0003")
    assert sell.kind == "sell"
    assert sell.cash_effect == Decimal("500.00")
    assert sell.quantity_effect == Decimal("-5")


def test_date_only_stays_date_only(base):
    """Check date only stays date only."""
    buy = by_pid(base, "CANARY-TX-0001")
    assert buy.date_precision == "date"
    assert buy.event_date == date(2026, 3, 6)
    assert buy.event_time is None
    assert buy.settlement_date is None


def test_real_timestamp_kept(fixture_loader):
    """Check real timestamp kept."""
    a = one(raw(date="2026-03-06T14:30:00-05:00"))
    assert a.date_precision == "datetime"
    assert a.event_date == date(2026, 3, 6)
    assert a.event_time == "2026-03-06T19:30:00Z"


def test_settlement_date_only_when_provided():
    """Check settlement date only when provided."""
    a = one(raw(settlement_date="2026-03-08"))
    assert a.settlement_date == date(2026, 3, 8)


def test_dividend_and_reinvestment_count_once(base):
    """Check dividend and reinvestment count once."""
    div = by_pid(base, "CANARY-TX-0004")
    rei = by_pid(base, "CANARY-TX-0005")
    assert div.kind == "dividend" and div.cash_effect == Decimal("12.34")
    assert div.quantity_effect == Decimal("0")
    assert rei.kind == "reinvestment"
    assert rei.cash_effect == Decimal("-12.34")
    assert rei.quantity_effect == Decimal("0.123412341")
    assert rei.income_effect is False
    assert div.income_effect is True
    assert sum(a.cash_effect for a in (div, rei)) == Decimal("0.00")


def test_fee_kind(base):
    """Check fee kind."""
    fee = by_pid(base, "CANARY-TX-0006")
    assert fee.kind == "fee" and fee.cash_effect == Decimal("-3.00")
    assert fee.fee == Decimal("3.00")
    assert fee.counted_cash_effect == Decimal("-3.00")


def test_transfers_are_not_performance(base):
    """Check transfers are not performance."""
    out = by_pid(base, "CANARY-TX-0007")
    inn = by_pid(base, "CANARY-TX-0008")
    assert (out.kind, inn.kind) == ("transfer_out", "transfer_in")
    assert out.cash_effect == Decimal("-1000.00")
    assert inn.cash_effect == Decimal("1000.00")
    assert out.performance_flow is False and inn.performance_flow is False
    assert "transfer_counterpart_unmatched" in out.review_flags
    assert out.instrument_kind is None


def test_split_is_not_a_trade(base):
    """Check split is not a trade."""
    split = by_pid(base, "CANARY-TX-0009")
    assert split.kind == "split"
    assert split.quantity_effect == Decimal("15")
    assert split.cash_effect == Decimal("0")
    assert split.kind not in ("buy", "sell")


def test_option_expiration_no_equity_trade(base):
    """Check option expiration no equity trade."""
    opt = by_pid(base, "CANARY-TX-0010")
    assert opt.kind == "option_expiration"
    assert opt.instrument_kind == "option"
    assert opt.quantity_effect == Decimal("-3")
    assert opt.publishable is False
    assert "option_lifecycle_quarantined" in opt.coverage_notes


def test_multicurrency_fx(base):
    """Check multicurrency fx."""
    cad = by_pid(base, "CANARY-TX-0011")
    assert cad.cash_currency == "CAD"
    assert cad.fx_rate == Decimal("1.350000")


def test_reversal_is_explicit_and_unlinked_without_structured_target(fixture_loader):
    """Check reversal is explicit and unlinked without structured target."""
    batch = act.normalize_activity_pages(
        _pages("corrections", loader=fixture_loader), account_ref=ACCT
    )
    rev = by_pid(batch, "CANARY-TX-0013")
    assert rev.kind == "reversal"
    assert rev.lifecycle == "reversal"
    assert rev.cash_effect == Decimal("-500.00")
    assert rev.quantity_effect == Decimal("5")
    assert rev.reverses_identity_key is None
    assert "reversal_target_unlinked" in rev.review_flags
    assert rev.publishable is False


def test_reversal_links_structured_target():
    """Check reversal links structured target."""
    target = one(raw(transaction_id="T-9"))
    rev = one(raw(transaction_id="R-1", type="REVERSAL", reverses_transaction_id="T-9"))
    assert rev.reverses_identity_key == target.identity_key
    assert "reversal_target_unlinked" not in rev.review_flags


def test_cancelled_status_is_explicit_and_not_counted():
    """Check cancelled status is explicit and not counted."""
    a = one(raw(status="CANCELLED"))
    assert a.status == "cancelled"
    assert a.cash_effect == Decimal("-10.00")
    assert a.counted_cash_effect == Decimal("0")
    assert a.counted_quantity_effect == Decimal("0")
    assert a.publishable is False


def test_effective_counts_equal_effects():
    """Check effective counts equal effects."""
    a = one(raw())
    assert a.counted_cash_effect == a.cash_effect
    assert a.counted_quantity_effect == a.quantity_effect


# ---- unknown and distinct absent states -------------------------------------


@pytest.mark.parametrize("t", ["FROBNICATE", "buy_to_open_x", ""])
def test_unknown_type_staged_never_buy_sell(t):
    """Check unknown type staged never buy sell."""
    a = one(raw(type=t))
    assert a.kind == "unknown"
    assert a.original_type == t
    assert a.publishable is False
    assert any(n.startswith("unknown_type") for n in a.coverage_notes)
    assert a.cash_effect == Decimal("-10.00")


def test_missing_type_is_unknown():
    """Check missing type is unknown."""
    rec = raw()
    del rec["type"]
    a = one(rec)
    assert a.kind == "unknown" and a.original_type is None
    assert "type_missing" in a.coverage_notes


def test_type_case_insensitive_original_preserved():
    """Check type case insensitive original preserved."""
    a = one(raw(type="Buy"))
    assert a.kind == "buy" and a.original_type == "Buy"


def test_zero_null_missing_unsupported_distinct():
    """Check zero null missing unsupported distinct."""
    zero = one(raw(units="0"))
    null = one(raw(units=None))
    rec = raw()
    del rec["units"]
    missing = one(rec)
    bad = one(raw(units="abc"))
    flt = one(raw(units=1.5))
    assert zero.quantity_effect == Decimal("0") and zero.states["units"] == "zero"
    assert null.quantity_effect is None and null.states["units"] == "null"
    assert missing.quantity_effect is None and missing.states["units"] == "missing"
    assert bad.quantity_effect is None and bad.states["units"] == "unsupported"
    assert flt.quantity_effect is None and flt.states["units"] == "unsupported"
    assert bad.publishable is False and flt.publishable is False
    assert len({zero.content_hash, null.content_hash, missing.content_hash}) == 3


@pytest.mark.parametrize("v", ["NaN", "Infinity", "-Infinity", "1e999999999"])
def test_non_finite_unsupported(v):
    """Check non finite unsupported."""
    assert one(raw(amount=v)).states["amount"] == "unsupported"


def test_decimal_precision_never_float():
    """Check decimal precision never float."""
    a = one(raw(amount="-0.10000000"))
    assert a.cash_effect == Decimal("-0.10000000")


def test_canary_amount_exact(base):
    """Check canary amount exact."""
    buy = by_pid(base, "CANARY-TX-0001")
    assert buy.cash_effect == -Decimal(CANARY_AMOUNT)


def test_sign_conflict_flagged_not_flipped():
    """Check sign conflict flagged not flipped."""
    a = one(raw(amount="10.00"))
    assert a.cash_effect == Decimal("10.00")
    assert "sign_conflict_cash" in a.review_flags
    assert a.publishable is False


def test_missing_currency_is_xxx_never_usd():
    """Check missing currency is xxx never usd."""
    rec = raw()
    del rec["priced_in"]
    a = one(rec)
    assert a.cash_currency == "XXX" and a.states["currency"] == "missing"
    assert one(raw(priced_in=None)).cash_currency == "XXX"
    assert one(raw(priced_in=None)).states["currency"] == "null"


@pytest.mark.parametrize(
    "field,val",
    [
        ("amount", "1.123456789"),  # 9 fractional digits > 8
        ("amount", "12345678901234567.00"),  # 17 integer digits > 16
        ("units", "1.1234567890123"),  # 13 > 12
        ("price", "1.12345678901"),  # 11 > 10
        ("fee", "0.000000001"),
        ("fx_rate", "1.1234567890123"),
    ],
)
def test_excess_digits_rejected_not_rounded(field, val):
    """Check excess digits rejected not rounded."""
    a = one(raw(**{field: val}))
    state_key = field
    assert a.states[state_key] == "unsupported"
    assert f"unsupported_{field}" in a.review_flags
    assert a.publishable is False


def test_max_scale_values_accepted():
    """Check max scale values accepted."""
    a = one(
        raw(
            amount="-1234567890123456.12345678",
            units="123456789012345678.123456789012",
            price="12345678901234.1234567890",
            fee="1.00000000",
            fx_rate="1.123456789012",
        )
    )
    assert a.states["amount"] == "present" and a.states["units"] == "present"
    assert a.states["price"] == "present" and a.states["fx_rate"] == "present"
    assert one(raw(amount="1.1000000000000")).states["amount"] in ("present",)


def test_non_cash_priced_in_unsupported():
    """Check non cash priced in unsupported."""
    a = one(raw(priced_in={"kind": "crypto", "code": "BTC"}))
    assert a.states["currency"] == "unsupported"
    assert a.publishable is False


def test_unparsable_date_unsupported():
    """Check unparsable date unsupported."""
    a = one(raw(date="not-a-date"))
    assert a.event_date is None and a.states["date"] == "unsupported"
    assert a.publishable is False


# ---- identity, replay, corrections ------------------------------------------


def test_identity_stable_and_account_source_scoped():
    """Check identity stable and account source scoped."""
    a = one(raw())
    b = one(raw())
    assert a.identity_key == b.identity_key
    other_acct = act.normalize_activity_pages(
        [{"data": [raw()]}], account_ref="A-2"
    ).activities[0]
    other_src = act.normalize_activity_pages(
        [{"data": [raw()]}], account_ref="A-1", source="other"
    ).activities[0]
    assert len({a.identity_key, other_acct.identity_key, other_src.identity_key}) == 3
    assert a.identity_kind == "provider_id"


def test_replay_same_id_same_content(base, base_pages):
    """Check replay same id same content."""
    again = act.normalize_activity_pages(
        base_pages, account_ref=ACCT, prior=base.activities
    )
    assert again.counts["replay"] == 11 and again.counts["new"] == 0
    assert again.superseded == ()
    assert again.batch_hash == base.batch_hash
    assert [a.revision for a in again.activities] == [1] * 11


def test_correction_links_prior_revision(base, fixture_loader):
    """Check correction links prior revision."""
    corr = act.normalize_activity_pages(
        _pages("corrections", loader=fixture_loader),
        account_ref=ACCT,
        prior=base.activities,
    )
    new = by_pid(corr, "CANARY-TX-0001")
    old = by_pid(base, "CANARY-TX-0001")
    assert new.outcome == "correction"
    assert new.revision == 2
    assert new.supersedes_content_hash == old.content_hash
    assert new.identity_key == old.identity_key
    assert new.cash_effect == Decimal("-987000.000")
    assert new.content_hash != old.content_hash
    assert new.status == "effective"
    assert len(corr.superseded) == 1
    sup = corr.superseded[0]
    assert sup.status == "superseded" and sup.content_hash == old.content_hash
    assert sup.counted_cash_effect == Decimal("0")
    assert sup.superseded_by_content_hash == new.content_hash
    assert corr.counts["correction"] == 1 and corr.counts["new"] == 1


def test_description_only_change_is_replay():
    """Check description only change is replay."""
    a = one(raw(description="first"))
    b = act.normalize_activity_pages(
        [{"data": [raw(description="second")]}], account_ref="A-1", prior=[a]
    )
    assert b.counts["replay"] == 1


def test_third_revision_increments():
    """Check third revision increments."""
    a = one(raw())
    b = act.normalize_activity_pages(
        [{"data": [raw(amount="-11.00")]}], account_ref="A-1", prior=[a]
    ).activities[0]
    c = act.normalize_activity_pages(
        [{"data": [raw(amount="-12.00")]}], account_ref="A-1", prior=[a, b]
    )
    assert c.activities[0].revision == 3
    assert c.activities[0].supersedes_content_hash == b.content_hash


def test_prior_absent_in_batch_not_deleted(base, fixture_loader):
    """Check prior absent in batch not deleted."""
    late = act.normalize_activity_pages(
        _pages("late_activity", loader=fixture_loader),
        account_ref=ACCT,
        prior=base.activities,
    )
    assert len(late.activities) == 1 and late.superseded == ()
    assert late.counts["new"] == 1


def test_distinct_ids_never_collapsed():
    """Check distinct ids never collapsed."""
    batch = act.normalize_activity_pages(
        [{"data": [raw(transaction_id="A"), raw(transaction_id="B")]}],
        account_ref="A-1",
    )
    assert len(batch.activities) == 2
    assert batch.activities[0].identity_key != batch.activities[1].identity_key
    assert batch.activities[0].content_hash == batch.activities[1].content_hash


def test_page_overlap_same_id_same_content_deduped(fixture_loader):
    """Check page overlap same id same content deduped."""
    pages = _pages("page_1", "page_2", "page_2_shifted", loader=fixture_loader)
    batch = act.normalize_activity_pages(pages, account_ref=ACCT)
    ids = [a.provider_activity_id for a in batch.activities]
    assert len(ids) == len(set(ids))
    assert batch.counts["page_duplicates"] > 0


def test_same_batch_conflicting_content_flagged():
    """Check same batch conflicting content flagged."""
    batch = act.normalize_activity_pages(
        [{"data": [raw(), raw(amount="-11.00")]}], account_ref="A-1"
    )
    assert len(batch.activities) == 2
    assert all(a.status == "conflict" for a in batch.activities)
    assert all(
        "conflicting_content_same_batch" in a.review_flags for a in batch.activities
    )
    assert all(a.publishable is False for a in batch.activities)
    assert batch.counts["conflicts"] == 2
    assert [a.revision for a in batch.activities] == [1, 1]


def test_idless_identical_events_use_occurrence(fixture_loader):
    """Check idless identical events use occurrence."""
    batch = act.normalize_activity_pages(
        _pages("identical_events_null_id", loader=fixture_loader), account_ref=ACCT
    )
    a, b = batch.activities
    assert a.provider_activity_id is None and a.identity_kind == "fingerprint"
    assert a.identity_key != b.identity_key
    assert sorted((a.occurrence_index, b.occurrence_index)) == [1, 2]
    assert a.content_hash == b.content_hash
    assert all("ambiguous_identical_records" in x.review_flags for x in (a, b))
    assert all(x.publishable is False for x in (a, b))


def test_idless_single_event_not_ambiguous_and_stable():
    """Check idless single event not ambiguous and stable."""
    rec = raw(transaction_id=None)
    a = one(rec)
    assert a.occurrence_index == 1
    assert "ambiguous_identical_records" not in a.review_flags
    assert one(rec).identity_key == a.identity_key


def test_idless_missing_key_same_as_null():
    """Check idless missing key same as null."""
    rec = raw()
    del rec["transaction_id"]
    assert one(rec).identity_key == one(raw(transaction_id=None)).identity_key


def test_empty_string_id_treated_as_idless():
    """Check empty string id treated as idless."""
    a = one(raw(transaction_id="  "))
    assert a.identity_kind == "fingerprint"


def test_idless_replay_against_prior():
    """Check idless replay against prior."""
    a = one(raw(transaction_id=None))
    b = act.normalize_activity_pages(
        [{"data": [raw(transaction_id=None)]}], account_ref="A-1", prior=[a]
    )
    assert b.counts["replay"] == 1 and b.activities[0].revision == 1


# ---- determinism ------------------------------------------------------------


def test_order_independent(base_pages):
    """Check order independent."""
    ref = act.normalize_activity_pages(base_pages, account_ref=ACCT)
    for perm in itertools.permutations(base_pages):
        got = act.normalize_activity_pages(list(perm), account_ref=ACCT)
        assert got.batch_hash == ref.batch_hash
        assert got.activities == ref.activities
    rng = random.Random(7)  # noqa: S311
    flat = [r for p in base_pages for r in p["data"]]
    rng.shuffle(flat)
    mixed = [{"data": flat[:5]}, {"data": flat[5:]}]
    assert (
        act.normalize_activity_pages(mixed, account_ref=ACCT).batch_hash
        == ref.batch_hash
    )


def test_idless_order_independent(fixture_loader):
    """Check idless order independent."""
    p = _pages("identical_events_null_id", loader=fixture_loader)
    q = copy.deepcopy(p)
    q[0]["data"].reverse()
    assert (
        act.normalize_activity_pages(p, account_ref=ACCT).batch_hash
        == act.normalize_activity_pages(q, account_ref=ACCT).batch_hash
    )


def test_batch_hash_changes_with_content_and_version(base_pages, monkeypatch):
    """Check batch hash changes with content and version."""
    ref = act.normalize_activity_pages(base_pages, account_ref=ACCT)
    changed = copy.deepcopy(base_pages)
    changed[0]["data"][0]["amount"] = "-1.00"
    assert (
        act.normalize_activity_pages(changed, account_ref=ACCT).batch_hash
        != ref.batch_hash
    )
    monkeypatch.setattr(at, "NORMALIZER_VERSION", "snaptrade-activities/999")
    assert (
        act.normalize_activity_pages(base_pages, account_ref=ACCT).batch_hash
        != ref.batch_hash
    )


def test_input_not_mutated(base_pages):
    """Check input not mutated."""
    snap = json.dumps(base_pages, default=str, sort_keys=True)
    act.normalize_activity_pages(base_pages, account_ref=ACCT)
    assert json.dumps(base_pages, default=str, sort_keys=True) == snap


def test_empty_pages(fixture_loader):
    """Check empty pages."""
    batch = act.normalize_activity_pages(
        _pages("empty_initial_sync", loader=fixture_loader), account_ref=ACCT
    )
    assert batch.activities == () and batch.counts["new"] == 0
    assert act.normalize_activity_pages([], account_ref=ACCT).activities == ()


def test_malformed_page_raises_class_only(fixture_loader):
    """Check malformed page raises class only."""
    page = fixture_loader(f"{T}transactions_malformed_page.json")
    with pytest.raises(at.ActivityNormalizationError) as exc:
        act.normalize_activity_pages([page], account_ref=ACCT)
    assert CANARY_ACCOUNT_NUMBER not in str(exc.value)


def test_non_dict_record_raises():
    """Check non dict record raises."""
    with pytest.raises(at.ActivityNormalizationError):
        act.normalize_activity_pages([{"data": ["x"]}], account_ref="A")


def test_bare_list_page_rejected_as_malformed():
    """Check bare list page rejected as malformed."""
    with pytest.raises(at.ActivityNormalizationError):
        act.normalize_activity_pages([[raw()]], account_ref="A-1")


def test_pagination_count_mismatch_noted(base_pages):
    """Check pagination count mismatch noted."""
    batch = act.normalize_activity_pages(base_pages[:2], account_ref=ACCT)
    assert "pagination_count_mismatch" in batch.coverage_notes
    full = act.normalize_activity_pages(base_pages, account_ref=ACCT)
    assert "pagination_count_mismatch" not in full.coverage_notes


def test_coverage_summary(base):
    """Check coverage summary."""
    assert base.kind_counts["buy"] == 3
    assert base.unknown_types == ()
    assert base.date_range == (date(2026, 3, 6), date(2026, 11, 2))


def test_unknown_types_listed_sorted():
    """Check unknown types listed sorted."""
    batch = act.normalize_activity_pages(
        [
            {
                "data": [
                    raw(transaction_id="1", type="ZED"),
                    raw(transaction_id="2", type="ALPHA"),
                ]
            }
        ],
        account_ref="A",
    )
    assert batch.unknown_types == ("ALPHA", "ZED")


# ---- privacy -----------------------------------------------------------------


def test_no_description_or_account_in_repr_or_logs(base, caplog, fixture_loader):
    """Check no description or account in repr or logs."""
    caplog.set_level("DEBUG")
    pages = _pages("page_1", loader=fixture_loader)
    batch = act.normalize_activity_pages(pages, account_ref=ACCT)
    text = repr(batch) + "".join(repr(a) for a in batch.activities)
    text += str(batch.activities[0]) + caplog.text
    for needle in ("CANARY BUY", "CANARY DIVIDEND", ACCT, CANARY_SYMBOL, CANARY_AMOUNT):
        assert needle not in text
    assert "description" not in {
        f.name for f in at.NormalizedActivity.__dataclass_fields__.values()
    }


def test_account_masked(base):
    """Check account masked."""
    a = base.activities[0]
    assert a.account_masked == "****9999"
    assert ACCT not in a.account_masked
    assert one(raw()).account_masked == "****"


def test_exceptions_do_not_leak_values():
    """Check exceptions do not leak values."""
    with pytest.raises(at.ActivityNormalizationError) as exc:
        act.normalize_activity_pages(
            [{"data": [{"description": "SECRET-DESC"}, 5]}], account_ref=ACCT
        )
    assert "SECRET-DESC" not in str(exc.value) and ACCT not in str(exc.value)


def test_module_does_no_io():
    """Check module does no io."""
    import ast
    import inspect

    banned = {
        "socket",
        "requests",
        "httpx",
        "logging",
        "mysql",
        "pymysql",
        "sqlalchemy",
        "urllib",
        "os",
        "pathlib",
    }
    for mod in (act, at):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names = {(node.module or "").split(".")[0]}
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") in (
                "open",
                "print",
            ):
                raise AssertionError("io call")
            else:
                continue
            assert not names & banned, names


def test_docstring_documents_sign_convention():
    """Check docstring documents sign convention."""
    assert "cash_effect" in act.__doc__ and "quantity_effect" in act.__doc__
    assert "sign" in act.__doc__.lower()


# ---- review fixes (#1555/#1556) ----


@pytest.mark.parametrize(
    "rec,flag",
    [
        ({"transaction_id": "1", "type": "BUY"}, "missing_amount"),
        ({"transaction_id": "1", "type": "BUY"}, "missing_units"),
        ({"transaction_id": "1", "type": "BUY"}, "missing_date"),
        (raw(amount=None), "missing_amount"),
        (raw(units=None), "missing_units"),
        (raw(date=None), "missing_date"),
    ],
)
def test_missing_core_fields_block_publication(rec, flag):
    """A bare BUY must not publish as zero cash in XXX."""
    a = one(rec)
    assert flag in a.review_flags
    assert a.publishable is False


def test_explicit_zero_amount_is_publishable():
    """Explicit zero stays distinct from missing."""
    a = one(raw(amount="0", units="0"))
    assert a.publishable is True


def test_missing_units_ok_for_dividend():
    """Dividend has no qty_sign so units may be absent."""
    rec = raw(type="DIVIDEND", amount="5")
    rec.pop("units")
    assert one(rec).publishable is True


def test_conflict_prior_order_independent():
    """Same-batch conflicts passed back as prior never replay."""
    batch = act.normalize_activity_pages(
        [{"data": [raw(amount="-10.00"), raw(amount="-11.00")]}], account_ref="A-1"
    )
    conflicts = list(batch.activities)
    assert len(conflicts) == 2
    outs = []
    for order in (conflicts, conflicts[::-1]):
        for rec in (raw(amount="-10.00"), raw(amount="-11.00")):
            r = act.normalize_activity_pages(
                [{"data": [rec]}], account_ref="A-1", prior=order
            )
            outs.append((rec["amount"], r))
    for amount in ("-10.00", "-11.00"):
        mine = [r for a, r in outs if a == amount]
        assert mine[0].batch_hash == mine[1].batch_hash
        assert mine[0].counts == mine[1].counts
        (a0,) = mine[0].activities
        assert a0.outcome == at.OUTCOME_CORRECTION
        assert a0.publishable is False
        assert a0.revision == 2


@pytest.mark.parametrize(
    "val",
    ["1E+5", "1_0", "+5", " 5", "5 ", "1e2", "٥"],
)
def test_decimal_parsing_matches_common(val):
    """Both normalizers reject the same malformed text."""
    a = one(raw(amount=val))
    assert a.states["amount"] == "unsupported"
    assert a.cash_effect is None


def test_negative_zero_normalised():
    """-0 has no sign."""
    a = one(raw(amount="-0", type="DIVIDEND"))
    assert a.cash_effect == 0 and not a.cash_effect.is_signed()
    assert a.states["amount"] == "zero"


def test_scale_checked_without_context_rounding():
    """30 fractional digits are not rounded away by a 28-digit context."""
    a = one(raw(amount="1." + "0" * 20 + "1"))
    assert a.states["amount"] == "unsupported"
    a = one(raw(amount=Decimal("1." + "0" * 40 + "1")))
    assert a.states["amount"] == "unsupported"


def test_offset_timestamp_keeps_local_date():
    """A -05:00 evening timestamp stays on the provider's local date."""
    a = one(raw(date="2024-01-01T19:00:00-05:00"))
    assert a.event_date == date(2024, 1, 1)
    assert a.date_precision == "datetime"
    assert a.event_time == "2024-01-02T00:00:00Z"


def test_bad_settlement_date_flagged():
    """Unparsable settlement date is flagged, not dropped."""
    a = one(raw(settlement_date="garbage"))
    assert "unsupported_settlement_date" in a.review_flags
    assert a.publishable is False


@pytest.mark.parametrize("code", ["usd1", "US", "ßss", "", "US$", "us d"])
def test_invalid_currency_flagged(code):
    """Bad codes become XXX plus a flag."""
    a = one(raw(priced_in={"kind": "cash", "code": code}))
    assert a.cash_currency == "XXX"
    assert "unsupported_currency" in a.review_flags

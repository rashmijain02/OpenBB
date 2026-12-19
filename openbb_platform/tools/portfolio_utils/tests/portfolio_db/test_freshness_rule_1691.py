"""One freshness rule and vocabulary on every surface (#1691).

Boundary tests at exactly 36 h (warn) and 72 h (escalate) for the shared
function, the canonical read API, the SnapTrade mirror read API (MAPI), the
connection panel, the PM canonical reader, the advisor account register and
the metrics exporter. Everything is in memory or a temp SQLite store.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone

import pytest
from portfolio_utils.import_wizard import advisor_accounts, connector_panel, networth
from portfolio_utils.portfolio_db import freshness, metrics_exporter
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorReadService,
    MirrorScope,
)

from ..snaptrade import mirror_read_fakes as mfakes
from .read_api_fakes import (
    ACCOUNT,
    NOW,
    OWNER,
    FakeRepository,
    generation,
    seeded_store as read_store,
)

H36 = timedelta(hours=36)
H72 = timedelta(hours=72)
EPS = timedelta(seconds=1)


# -- the shared function ------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "state"),
    [
        (H36 - EPS, "fresh"),
        (H36, "warn"),
        (H72 - EPS, "warn"),
        (H72, "escalate"),
    ],
)
def test_shared_classify_boundaries(age, state):
    assert freshness.classify(NOW - age, NOW) == state


def test_shared_vocabulary_and_stale_mapping():
    assert freshness.STATES == ("fresh", "warn", "escalate", "unknown")
    assert [freshness.is_stale(s) for s in freshness.STATES] == [
        False,
        True,
        True,
        False,
    ]
    assert freshness.classify(None, NOW) == "unknown"
    assert freshness.classify(NOW + EPS, NOW) == "unknown"


def test_shared_classify_rejects_inverted_thresholds():
    with pytest.raises(ValueError):
        freshness.classify(NOW, NOW, warn_after=H72, escalate_after=H36)


def test_cadence_thresholds_warn_the_first_day_past_the_cadence():
    warn, escalate = freshness.cadence_thresholds(7)
    day = datetime(2026, 12, 1)
    at = {
        n: freshness.classify(
            day, day + timedelta(days=n), warn_after=warn, escalate_after=escalate
        )
        for n in (7, 8, 14, 15)
    }
    assert at == {7: "fresh", 8: "warn", 14: "warn", 15: "escalate"}


def test_stale_warnings_codes():
    assert freshness.stale_warnings("fresh") == []
    assert freshness.stale_warnings("unknown") == []
    assert [w["code"] for w in freshness.stale_warnings("warn")] == ["stale"]
    assert [w["code"] for w in freshness.stale_warnings("escalate")] == [
        "stale",
        "stale_escalated",
    ]


# -- canonical read API ------------------------------------------------------------


def _read(age):
    store = read_store()
    at = NOW - age
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(
        1, retrieved_at=at, valid_as_of=at, source_as_of=at
    )
    return ReadService(FakeRepository(store), clock=lambda: NOW).read_resource(
        OWNER, ACCOUNT, "positions"
    )


@pytest.mark.parametrize(
    ("age", "cache_state", "fresh_class", "codes"),
    [
        (H36 - EPS, "hit", "fresh", []),
        (H36, "stale", "warn", ["stale"]),
        (H72 - EPS, "stale", "warn", ["stale"]),
        (H72, "stale", "escalate", ["stale", "stale_escalated"]),
    ],
)
def test_read_api_boundaries(age, cache_state, fresh_class, codes):
    env = _read(age)
    assert env["cache_state"] == cache_state
    assert env["meta"]["freshness"] == fresh_class
    assert [w["code"] for w in env["warnings"]] == codes


def test_read_api_as_of_read_has_no_freshness_class():
    store = read_store()
    env = ReadService(FakeRepository(store), clock=lambda: NOW).read_resource(
        OWNER, ACCOUNT, "positions", as_of=NOW.replace(tzinfo=timezone.utc)
    )
    assert env["meta"]["freshness"] is None


# -- SnapTrade mirror read API (MAPI) ------------------------------------------------

SCOPE = MirrorScope(mfakes.OWNER, mfakes.BINDING, b"synthetic-ref-key-0001-0123456789")


def _sync_status(age):
    store = mfakes.seeded_store()
    last = mfakes.NOW - age
    store.runs = [mfakes.run(mfakes.RUN_1, mfakes.BINDING, "complete", last)]
    svc = MirrorReadService(
        mfakes.FakeMirrorRepository(store), clock=lambda: mfakes.NOW
    )
    return svc.sync_status(SCOPE)


@pytest.mark.parametrize(
    ("age", "fresh_class", "codes"),
    [
        (H36 - EPS, "fresh", []),
        (H36, "warn", ["stale"]),
        (H72, "escalate", ["stale", "stale_escalated"]),
    ],
)
def test_mapi_sync_status_boundaries(age, fresh_class, codes):
    body = _sync_status(age)
    assert body["meta"]["summary"]["freshness"] == fresh_class
    assert [w["code"] for w in body["warnings"]] == codes


def test_mapi_never_synced_is_unknown_without_warning():
    svc = MirrorReadService(
        mfakes.FakeMirrorRepository(mfakes.MirrorStore()), clock=lambda: mfakes.NOW
    )
    body = svc.sync_status(SCOPE)
    assert body["meta"]["summary"]["freshness"] == "unknown"
    assert body["warnings"] == []


# -- connection panel ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "state"),
    [(H36 - EPS, "fresh"), (H36, "warn"), (H72 - EPS, "warn"), (H72, "escalate")],
)
def test_panel_boundaries(age, state):
    assert connector_panel.freshness(NOW - age, NOW) == state


# -- PM canonical reader ---------------------------------------------------------------


def test_pm_canonical_uses_the_shared_threshold():
    from portfolio_utils.pm import canonical  # pylint: disable=import-outside-toplevel

    assert canonical.DEFAULT_STALE_AFTER is freshness.WARN_AFTER


# -- advisor account register ------------------------------------------------------------


@pytest.mark.parametrize(
    ("age_days", "fresh_class", "status"),
    [
        (7, "fresh", "fresh"),
        (8, "warn", "stale"),
        (14, "warn", "stale"),
        (15, "escalate", "stale"),
    ],
)
def test_advisor_account_maps_to_shared_vocabulary(age_days, fresh_class, status):
    day = date(2026, 12, 1)
    state = advisor_accounts.AccountState(
        "Synth (****0001)", "Synth", "brokerage", True, False, 7
    )
    advisor_accounts.apply_freshness(state, day.isoformat(), day + timedelta(age_days))
    assert (state.freshness, state.status, state.age_days) == (
        fresh_class,
        status,
        age_days,
    )


# -- metrics exporter ----------------------------------------------------------------


def test_advisor_future_dated_row_is_unknown_not_fresh():
    # #1717: a row dated after as_of is not trusted; status and class agree.
    day = date(2026, 12, 10)
    state = advisor_accounts.AccountState(
        "Synth (****0001)", "Synth", "brokerage", True, False, 7
    )
    advisor_accounts.apply_freshness(state, day.isoformat(), day - timedelta(1))
    assert (state.freshness, state.status) == ("unknown", "unknown")
    snap = advisor_accounts.Snapshot(as_of=day - timedelta(1), register=[state])
    cards = {c["label"]: c["value"] for c in advisor_accounts.health_cards(snap, 0)}
    assert (cards["Fresh"], cards["Stale"], cards["Unknown"]) == (0, 0, 1)


def test_advisor_escalated_account_still_shows_stale_card():
    # Owner default (#1691/#1717): escalate at 2 x cadence + 1 day, but the
    # advisor cards keep one "Stale" count; no separate "Escalated" card.
    day = date(2026, 12, 1)
    states = []
    for n, age in enumerate((8, 15)):  # warn, escalate (cadence 7)
        state = advisor_accounts.AccountState(
            f"Synth (****000{n})", "Synth", "brokerage", True, False, 7
        )
        advisor_accounts.apply_freshness(state, day.isoformat(), day + timedelta(age))
        states.append(state)
    assert [s.freshness for s in states] == ["warn", "escalate"]
    snap = advisor_accounts.Snapshot(as_of=day + timedelta(15), register=states)
    cards = advisor_accounts.health_cards(snap, 0)
    labels = {c["label"]: c["value"] for c in cards}
    assert labels["Stale"] == 2 and labels["Fresh"] == 0
    assert not any("scalat" in c["label"] for c in cards)


def _exported_freshness(tmp_path, value) -> dict[str, str]:
    path = tmp_path / "health.json"
    path.write_text(json.dumps({"state": "idle", "freshness": value}), "utf-8")
    text = metrics_exporter.collect(path, now=NOW).render()
    out = {}
    for line in text.splitlines():
        match = re.fullmatch(
            r'snaptrade_worker_freshness\{freshness="([a-z_]+)"\} (\S+)', line
        )
        if match:
            out[match.group(1)] = match.group(2)
    return out


@pytest.mark.parametrize(
    ("age", "label"),
    [
        (None, "unknown"),
        (H36 - EPS, "fresh"),
        (H36, "warn"),
        (H72, "escalate"),
        (-EPS, "unknown"),  # future-dated
    ],
)
def test_metrics_exporter_labels_each_shared_class(tmp_path, age, label):
    """The exporter emits the class the shared rule produced, one-hot."""
    state = freshness.classify(None if age is None else NOW - age, NOW)
    exported = _exported_freshness(tmp_path, state)
    assert [k for k, v in exported.items() if v == "1"] == [label]
    assert set(exported) == {"fresh", "warn", "escalate", "unknown", "other"}


@pytest.mark.parametrize("legacy", ["stale", "ok", "FRESH", ""])
def test_metrics_exporter_maps_non_vocabulary_freshness_to_other(tmp_path, legacy):
    exported = _exported_freshness(tmp_path, legacy)
    assert [k for k, v in exported.items() if v == "1"] == ["other"]


@pytest.mark.parametrize("month_start", [None, date(2026, 12, 1)])
def test_networth_future_dated_line_is_unknown_like_advisor_cards(month_start):
    # #1717: net-worth lines and advisor cards use one rule for future dates.
    at = date(2026, 12, 9)
    assert networth._status("2026-12-10", at, 7, month_start) == "unknown"
    state = advisor_accounts.AccountState(
        "Synth (****0001)", "Synth", "brokerage", True, False, 7
    )
    advisor_accounts.apply_freshness(state, "2026-12-10", at)
    assert state.status == "unknown"


@pytest.mark.parametrize(
    ("day", "month_start", "status"),
    [
        ("2026-12-09", None, "fresh"),
        ("2026-12-01", None, "stale"),  # 8 days on a 7-day cadence
        ("2026-12-01", date(2026, 12, 1), "fresh"),
        ("2026-11-30", date(2026, 12, 1), "stale"),
    ],
)
def test_networth_past_lines_keep_their_status(day, month_start, status):
    assert networth._status(day, date(2026, 12, 9), 7, month_start) == status


def test_coverage_names_future_dated_rows_as_unknown():
    at = date(2026, 12, 9)
    state = advisor_accounts.AccountState(
        "Synth (****0001)", "Synth", "brokerage", True, False, 7
    )
    advisor_accounts.apply_freshness(state, "2026-12-10", at)
    text = advisor_accounts.coverage_markdown(
        advisor_accounts.Snapshot(as_of=at, register=[state])
    )
    assert (
        "Unknown (no data on file or dated in the future): 1 (Synth (****0001))" in text
    )

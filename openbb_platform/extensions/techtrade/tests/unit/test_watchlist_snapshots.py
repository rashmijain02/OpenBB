"""Bounded per-symbol watchlist signal snapshots (#209, consumed by AC-18 #1509)."""

# ruff: noqa: D103

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import openbb_techtrade.jobs as jobs_module
import openbb_techtrade.snapshot.watchlist as watchlist_module
import pytest
from openbb_core.app.jobs.models import JobContext
from openbb_techtrade.jobs import WatchlistSignalsParams, get_job_definitions
from openbb_techtrade.models import IndicatorVote, MoverSignal
from openbb_techtrade.snapshot.registry import DEFAULT_DATASET_REGISTRY
from openbb_techtrade.snapshot.store import (
    SnapshotRow,
    SnapshotState,
    SnapshotStatus,
    SqliteSnapshotStore,
)
from openbb_techtrade.snapshot.watchlist import (
    MAX_WATCHLIST_SYMBOLS,
    WATCHLIST_DATASET,
    WatchlistSignalsAdapter,
    normalize_watchlist_symbols,
    validate_watchlist_snapshot,
    watchlist_entity_key,
)

SESSION = date(2026, 9, 11)


def _signal(symbol: str, session: date, score: float = 0.5) -> MoverSignal:
    return MoverSignal(
        symbol=symbol,
        segment="watchlist",
        as_of=session,
        score=score,
        direction="long" if score > 0.2 else "flat",
        votes=[
            IndicatorVote(family="trend", name="ema_cross", vote=1.0, weight=0.4),
            IndicatorVote(family="momentum", name="rsi", vote=-0.5, weight=0.3),
            IndicatorVote(family="volume", name="obv", vote=0.0, weight=0.3),
        ],
        rank_in_segment=1,
    )


def _fake_signal_fn(calls: list[str]):
    def _fn(symbol: str, session: date, preset: str) -> list[MoverSignal]:
        calls.append(f"{symbol}:{session.isoformat()}:{preset}")
        return [_signal(symbol, session)]

    return _fn


def test_normalize_dedupes_uppercases_and_caps() -> None:
    assert normalize_watchlist_symbols([" aapl", "MSFT", "AAPL", ""]) == [
        "AAPL",
        "MSFT",
    ]
    too_many = [f"S{i}" for i in range(MAX_WATCHLIST_SYMBOLS + 1)]
    with pytest.raises(ValueError, match="at most 25"):
        normalize_watchlist_symbols(too_many)
    with pytest.raises(ValueError, match="invalid watchlist symbol"):
        normalize_watchlist_symbols(["<script>"])


def test_entity_key_is_canonical_symbol_key() -> None:
    assert watchlist_entity_key("brk.b") == "symbol=brk.b"
    assert MAX_WATCHLIST_SYMBOLS == 25
    # No underscore: canonical_key would rewrite it to a space.
    assert DEFAULT_DATASET_REGISTRY.require(WATCHLIST_DATASET).name == WATCHLIST_DATASET


def test_adapter_payload_carries_votes_and_vote_tally() -> None:
    calls: list[str] = []
    adapter = WatchlistSignalsAdapter(
        ["aapl", "msft"], preset="breakout", signal_fn=_fake_signal_fn(calls)
    )
    assert list(adapter.entity_keys()) == ["symbol=aapl", "symbol=msft"]

    computed = adapter.compute("symbol=aapl", SESSION)

    assert calls == ["AAPL:2026-09-11:breakout"]
    payload = computed.payload
    assert payload["symbol"] == "AAPL"
    assert payload["as_of_session"] == "2026-09-11"
    assert payload["exchange_calendar"] == "XNYS"
    assert payload["preset"] == "breakout"
    (row,) = payload["rows"]
    assert row["score"] == 0.5
    assert row["direction"] == "long"
    assert (row["long_votes"], row["short_votes"], row["flat_votes"]) == (1, 1, 1)
    assert row["votes"][0] == {
        "family": "trend",
        "name": "ema_cross",
        "vote": 1.0,
        "weight": 0.4,
    }
    assert computed.row_count == 1


def test_adapter_refuses_a_signal_for_another_symbol() -> None:
    adapter = WatchlistSignalsAdapter(
        ["AAPL"], signal_fn=lambda _s, session, _p: [_signal("MSFT", session)]
    )
    with pytest.raises(RuntimeError, match="no signal"):
        adapter.compute("symbol=aapl", SESSION)


def _row(payload: dict) -> SnapshotRow:
    return SnapshotRow(
        dataset=WATCHLIST_DATASET,
        entity_key="symbol=aapl",
        as_of_session=SESSION,
        created_at=datetime(2026, 9, 11, 22, tzinfo=timezone.utc),
        job_run_id="r1",
        status=SnapshotStatus.OK,
        state=SnapshotState.STAGING,
        payload=payload,
        row_count=len(payload.get("rows", [])),
    )


def test_validator_rejects_symbol_mismatch_and_bad_score() -> None:
    good = WatchlistSignalsAdapter(["AAPL"], signal_fn=_fake_signal_fn([])).compute(
        "symbol=aapl", SESSION
    )
    assert validate_watchlist_snapshot(_row(good.payload), None).ok

    # Internally consistent MSFT payload staged under the AAPL key.
    wrong_symbol = {
        **good.payload,
        "symbol": "MSFT",
        "rows": [{**good.payload["rows"][0], "symbol": "MSFT"}],
    }
    verdict = validate_watchlist_snapshot(_row(wrong_symbol), None)
    assert not verdict.ok
    assert verdict.reason == "payload symbol does not match key"

    mismatched_row = {
        **good.payload,
        "rows": [{**good.payload["rows"][0], "symbol": "MSFT"}],
    }
    assert not validate_watchlist_snapshot(_row(mismatched_row), None).ok

    bad_score = {
        **good.payload,
        "rows": [{**good.payload["rows"][0], "score": 3.0}],
    }
    assert not validate_watchlist_snapshot(_row(bad_score), None).ok


def _definition():
    return {d.name: d for d in get_job_definitions()}["techtrade.watchlist_signals"]


def test_job_is_registered_scheduled_and_bounded(monkeypatch) -> None:
    monkeypatch.delenv("OPENBB_JOBS_TIMEZONE", raising=False)
    definition = _definition()
    assert definition.schedule is not None
    assert (definition.schedule.hour, definition.schedule.minute) == (18, 15)
    assert definition.overlap_policy == "forbid"
    with pytest.raises(ValueError):
        WatchlistSignalsParams(symbols=[f"S{i}" for i in range(26)])


def test_job_default_symbols_come_from_env(monkeypatch) -> None:
    # No owner config store configured: the env list is the fallback (#1509).
    monkeypatch.delenv("IMPORT_WIZARD_MYSQL_DATABASE", raising=False)
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "aapl, msft,AAPL")
    assert WatchlistSignalsParams().symbols is None
    assert watchlist_module.resolve_default_watchlist().symbols == ["AAPL", "MSFT"]
    monkeypatch.delenv("TECHTRADE_WATCHLIST_SYMBOLS")
    assert watchlist_module.resolve_default_watchlist().symbols == []


def test_job_without_symbols_is_a_noop_and_opens_no_store(monkeypatch) -> None:
    def _boom(**_kwargs):
        raise AssertionError("store opened")

    monkeypatch.setattr(jobs_module, "get_default_snapshot_store", _boom)
    result = _definition().handler(
        JobContext(run_id="r1", job_name="techtrade.watchlist_signals"),
        WatchlistSignalsParams(symbols=[]),
    )
    assert result.summary == {"datasets": {}, "symbols": 0}
    assert result.warnings == ["no watchlist symbols configured"]


def test_job_persists_live_snapshot_per_symbol(monkeypatch, tmp_path: Path) -> None:
    store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    monkeypatch.setattr(
        jobs_module, "get_default_snapshot_store", lambda **_kwargs: store
    )
    calls: list[str] = []
    monkeypatch.setattr(watchlist_module, "_default_signal", _fake_signal_fn(calls))

    result = _definition().handler(
        JobContext(run_id="r1", job_name="techtrade.watchlist_signals"),
        WatchlistSignalsParams(symbols=["AAPL", "MSFT"]),
    )

    assert result.summary["datasets"][WATCHLIST_DATASET] == {
        "state": "succeeded",
        "n_ok": 2,
        "n_failed": 0,
    }
    assert sorted(call.split(":")[0] for call in calls) == ["AAPL", "MSFT"]
    reopened = SqliteSnapshotStore(tmp_path / "snapshots.db")
    live = reopened.get_live(WATCHLIST_DATASET, "symbol=msft")
    assert live is not None
    assert live.payload["rows"][0]["symbol"] == "MSFT"
    reopened.close()


def test_prune_covers_watchlist_dataset(monkeypatch) -> None:
    class _Store:
        def __init__(self) -> None:
            self.datasets: list[str] = []

        def prune(self, _policy, *, dataset):
            self.datasets.append(dataset)
            return 0

        def close(self) -> None:
            return None

    store = _Store()
    monkeypatch.setattr(
        jobs_module, "get_default_snapshot_store", lambda **_kwargs: store
    )
    definition = {d.name: d for d in get_job_definitions()}["techtrade.prune_snapshots"]
    definition.handler(
        JobContext(run_id="r1", job_name=definition.name),
        jobs_module.PruneSnapshotsParams(keep_sessions=2),
    )
    assert WATCHLIST_DATASET in store.datasets

"""Owner-config watchlist defaults and the watchlist manifest (AC-18 #1509)."""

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
    WATCHLIST_SET_DATASET,
    WATCHLIST_SET_KEY,
    resolve_default_watchlist,
    validate_watchlist_set_snapshot,
)

SESSION = date(2026, 9, 11)


def _signal(symbol: str, session: date) -> MoverSignal:
    return MoverSignal(
        symbol=symbol,
        segment="watchlist",
        as_of=session,
        score=0.5,
        direction="long",
        votes=[IndicatorVote(family="trend", name="ema", vote=1.0, weight=1.0)],
        rank_in_segment=1,
    )


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("TECHTRADE_WATCHLIST_SYMBOLS", raising=False)
    monkeypatch.delenv("IMPORT_WIZARD_MYSQL_DATABASE", raising=False)


def test_owner_config_wins_over_env(monkeypatch) -> None:
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "IBM")
    resolved = resolve_default_watchlist(
        config_reader=lambda: [
            {"symbol": "NVDA", "tags": ["ai", "semis"]},
            {"symbol": "jpm"},
        ]
    )
    assert resolved.source == "owner_config"
    assert [e.symbol for e in resolved.entries] == ["NVDA", "JPM"]
    assert resolved.entries[0].tags == ("ai", "semis")
    assert resolved.entries[1].tags == ()


def test_env_is_the_fallback_when_config_is_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "aapl, msft,AAPL")
    for reader in (lambda: None, lambda: []):
        resolved = resolve_default_watchlist(config_reader=reader)
        assert resolved.source == "env"
        assert [e.symbol for e in resolved.entries] == ["AAPL", "MSFT"]


def test_nothing_configured_is_empty_not_an_error() -> None:
    resolved = resolve_default_watchlist(config_reader=lambda: None)
    assert resolved.source == "none" and resolved.entries == ()


def test_defaults_are_capped_at_25_not_rejected(monkeypatch) -> None:
    many = [{"symbol": f"S{i}"} for i in range(30)]
    resolved = resolve_default_watchlist(config_reader=lambda: many)
    assert len(resolved.entries) == MAX_WATCHLIST_SYMBOLS
    assert resolved.truncated == 5
    monkeypatch.setenv(
        "TECHTRADE_WATCHLIST_SYMBOLS", ",".join(f"E{i}" for i in range(27))
    )
    resolved = resolve_default_watchlist(config_reader=lambda: None)
    assert len(resolved.entries) == MAX_WATCHLIST_SYMBOLS
    assert resolved.truncated == 2


def test_invalid_config_symbols_are_skipped_and_counted() -> None:
    resolved = resolve_default_watchlist(
        config_reader=lambda: [{"symbol": "^GSPC"}, {"symbol": "AMD"}, {"x": 1}]
    )
    assert [e.symbol for e in resolved.entries] == ["AMD"]
    assert resolved.invalid == 2


def test_failing_config_reader_falls_back_to_env(monkeypatch) -> None:
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "IBM")

    def _boom():
        raise RuntimeError("db down")

    assert resolve_default_watchlist(config_reader=_boom).source == "env"


def test_owner_config_reader_reads_the_version_in_force(tmp_path, monkeypatch):
    """Contract with AC-02: the real reader over a sandbox config store."""
    wizard_mod = pytest.importorskip("portfolio_utils.import_wizard.service")
    from portfolio_utils.import_wizard.publish import sandbox_target
    from portfolio_utils.import_wizard.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "sandbox.sqlite"))
    wizard = wizard_mod.Wizard(store, target)
    data = (
        b"schema_version: 1\nhousehold: household\nas_of: 2026-01-01\n"
        b"members:\n  - role: Owner\n"
        b"watchlist:\n  - symbol: NVDA\n    tags: [ai]\n  - symbol: XOM\n"
    )
    upload_id = wizard.submit(
        wizard_mod.UploadRequest(
            institution="owner", doc_type="config_yaml", filename="c.yaml", data=data
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(upload_id)
    items = watchlist_module.owner_config_watchlist(
        target, "household", date(2026, 6, 1)
    )
    assert [i["symbol"] for i in items] == ["NVDA", "XOM"]
    assert items[0]["tags"] == ["ai"]
    assert (
        watchlist_module.owner_config_watchlist(target, "household", date(2025, 1, 1))
        is None
    )


def _manifest_row(payload: dict) -> SnapshotRow:
    return SnapshotRow(
        dataset=WATCHLIST_SET_DATASET,
        entity_key=WATCHLIST_SET_KEY,
        as_of_session=SESSION,
        created_at=datetime(2026, 9, 11, 22, tzinfo=timezone.utc),
        job_run_id="r1",
        status=SnapshotStatus.OK,
        state=SnapshotState.STAGING,
        payload=payload,
        row_count=len(payload.get("rows", [])),
    )


def _good_manifest() -> dict:
    return {
        "rows": [{"symbol": "NVDA", "tags": ["ai"]}, {"symbol": "XOM", "tags": []}],
        "source": "owner_config",
        "truncated": 0,
        "invalid": 0,
        "as_of_session": SESSION.isoformat(),
        "exchange_calendar": "XNYS",
    }


def test_manifest_validator_accepts_good_and_refuses_bad() -> None:
    assert validate_watchlist_set_snapshot(_manifest_row(_good_manifest()), None).ok
    bad_symbol = _good_manifest()
    bad_symbol["rows"][0]["symbol"] = "nv da"
    assert not validate_watchlist_set_snapshot(_manifest_row(bad_symbol), None).ok
    bad_tags = _good_manifest()
    bad_tags["rows"][0]["tags"] = "ai"
    assert not validate_watchlist_set_snapshot(_manifest_row(bad_tags), None).ok
    bad_source = _good_manifest()
    bad_source["source"] = "guess"
    assert not validate_watchlist_set_snapshot(_manifest_row(bad_source), None).ok
    too_many = _good_manifest()
    too_many["rows"] = [{"symbol": f"S{i}", "tags": []} for i in range(26)]
    assert not validate_watchlist_set_snapshot(_manifest_row(too_many), None).ok
    assert DEFAULT_DATASET_REGISTRY.require(WATCHLIST_SET_DATASET)


def _definition():
    return {d.name: d for d in get_job_definitions()}["techtrade.watchlist_signals"]


def test_default_run_scores_config_symbols_and_publishes_manifest(
    monkeypatch, tmp_path: Path
) -> None:
    store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    monkeypatch.setattr(
        jobs_module, "get_default_snapshot_store", lambda **_kwargs: store
    )
    calls: list[str] = []

    def _fn(symbol, session, preset):
        calls.append(symbol)
        return [_signal(symbol, session)]

    monkeypatch.setattr(watchlist_module, "_default_signal", _fn)
    monkeypatch.setattr(
        watchlist_module,
        "_read_owner_config_watchlist",
        lambda: [{"symbol": "NVDA", "tags": ["ai"]}, {"symbol": "XOM"}],
    )
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "IBM")

    result = _definition().handler(
        JobContext(run_id="r1", job_name="techtrade.watchlist_signals"),
        WatchlistSignalsParams(),
    )

    assert sorted(calls) == ["NVDA", "XOM"]
    assert result.summary["source"] == "owner_config"
    assert result.summary["datasets"][WATCHLIST_SET_DATASET]["state"] == "succeeded"
    reopened = SqliteSnapshotStore(tmp_path / "snapshots.db")
    manifest = reopened.get_live(WATCHLIST_SET_DATASET, WATCHLIST_SET_KEY)
    assert manifest is not None
    assert manifest.payload["rows"] == [
        {"symbol": "NVDA", "tags": ["ai"]},
        {"symbol": "XOM", "tags": []},
    ]
    assert manifest.payload["source"] == "owner_config"
    reopened.close()


def test_explicit_symbols_do_not_overwrite_the_manifest(
    monkeypatch, tmp_path: Path
) -> None:
    store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    monkeypatch.setattr(
        jobs_module, "get_default_snapshot_store", lambda **_kwargs: store
    )
    monkeypatch.setattr(
        watchlist_module, "_default_signal", lambda s, d, p: [_signal(s, d)]
    )
    result = _definition().handler(
        JobContext(run_id="r1", job_name="techtrade.watchlist_signals"),
        WatchlistSignalsParams(symbols=["AAPL"]),
    )
    assert WATCHLIST_SET_DATASET not in result.summary["datasets"]
    assert result.summary["source"] == "explicit"
    assert WATCHLIST_DATASET in result.summary["datasets"]


def test_truncation_is_reported_as_a_warning(monkeypatch, tmp_path: Path) -> None:
    store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    monkeypatch.setattr(
        jobs_module, "get_default_snapshot_store", lambda **_kwargs: store
    )
    monkeypatch.setattr(
        watchlist_module, "_default_signal", lambda s, d, p: [_signal(s, d)]
    )
    monkeypatch.setattr(
        watchlist_module,
        "_read_owner_config_watchlist",
        lambda: [{"symbol": f"S{i}"} for i in range(27)],
    )
    result = _definition().handler(
        JobContext(run_id="r1", job_name="techtrade.watchlist_signals"),
        WatchlistSignalsParams(),
    )
    assert result.summary["symbols"] == MAX_WATCHLIST_SYMBOLS
    assert any("2 watchlist symbols beyond" in w for w in result.warnings)


def test_prune_covers_the_manifest_dataset(monkeypatch) -> None:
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
    assert WATCHLIST_SET_DATASET in store.datasets

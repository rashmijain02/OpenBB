"""Persisted backtest run store (#1512, AC-21 Backtest lab).

A small SQLite file that keeps finished backtest runs, their equity curves and
their validation reports (walk-forward / CPCV folds, PBO, deflated Sharpe and
the verdict), so read-only widgets can show them without ever running a
backtest. Writers: the ``run`` and legacy ``validate`` routes record what they
just computed (best effort; a validation links to the newest stored run with
the same config), jobs (``python -m openbb_backtest.run_store_job SPEC.json``) and
code that already holds a result. Readers open the file read-only.

* Retention: the newest ``OPENBB_BACKTEST_RUN_STORE_MAX_RUNS`` runs (default
  500) are kept; older runs are deleted with their equity, folds and reports.

* Location: ``OPENBB_BACKTEST_RUN_STORE`` or
  ``~/.openbb_platform/backtest/runs.sqlite`` (``HOME=/data`` in the image, so
  the file lives in the data volume).
* Unknown stays ``None`` (``NULL``): a missing IS Sharpe, PBO or price basis
  is never written as 0.
* Each run records the bundle price basis per symbol (#1385) when it is known.
* Logs carry counts and ids only, never values.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from math import comb, isfinite
from pathlib import Path
from typing import Any

from openbb_backtest.models import BacktestResult, ValidationReport

logger = logging.getLogger(__name__)

STORE_ENV = "OPENBB_BACKTEST_RUN_STORE"
MAX_RUNS_ENV = "OPENBB_BACKTEST_RUN_STORE_MAX_RUNS"
DEFAULT_MAX_RUNS = 500
METHODS = ("wfo", "cpcv")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS bt_runs (
        run_id TEXT PRIMARY KEY,
        recorded_at TEXT NOT NULL,
        strategy TEXT NOT NULL,
        strategy_review TEXT,
        backend TEXT,
        engine TEXT,
        start TEXT NOT NULL,
        end TEXT NOT NULL,
        symbols INTEGER NOT NULL,
        initial_cash TEXT NOT NULL,
        price_basis TEXT,
        metrics TEXT NOT NULL,
        config_sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS bt_equity (
        run_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        date TEXT NOT NULL,
        equity TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS bt_validations (
        run_id TEXT NOT NULL,
        method TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        pbo REAL,
        deflated_sharpe REAL,
        dsr_undefined_reason TEXT,
        min_btl_years REAL,
        oos_sharpe REAL,
        verdict TEXT NOT NULL,
        thresholds TEXT NOT NULL,
        n_groups INTEGER,
        n_test_groups INTEGER,
        embargo REAL,
        PRIMARY KEY (run_id, method)
    )""",
    """CREATE TABLE IF NOT EXISTS bt_folds (
        run_id TEXT NOT NULL,
        method TEXT NOT NULL,
        fold INTEGER NOT NULL,
        path_id INTEGER,
        is_sharpe REAL,
        oos_sharpe REAL,
        PRIMARY KEY (run_id, method, fold)
    )""",
)


def store_path() -> Path:
    """Return the run store path (``OPENBB_BACKTEST_RUN_STORE`` or the default)."""
    configured = os.environ.get(STORE_ENV, "").strip()
    if configured:
        return Path(configured)
    return Path.home() / ".openbb_platform" / "backtest" / "runs.sqlite"


def max_runs() -> int:
    """Retention bound: newest runs kept (``OPENBB_BACKTEST_RUN_STORE_MAX_RUNS``)."""
    raw = os.environ.get(MAX_RUNS_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_RUNS
    except ValueError:
        return DEFAULT_MAX_RUNS
    return value if value >= 1 else DEFAULT_MAX_RUNS


def _config_sha(config: Any) -> str:
    return hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest()


def _prune(conn: sqlite3.Connection, keep: int) -> int:
    """Delete runs beyond the newest ``keep`` and their rows; return the count."""
    stale = [
        (row[0],)
        for row in conn.execute(
            "SELECT run_id FROM bt_runs ORDER BY recorded_at DESC, run_id"
            " LIMIT -1 OFFSET ?",
            (keep,),
        ).fetchall()
    ]
    if stale:
        conn.executemany("DELETE FROM bt_folds WHERE run_id = ?", stale)
        conn.executemany("DELETE FROM bt_validations WHERE run_id = ?", stale)
        conn.executemany("DELETE FROM bt_equity WHERE run_id = ?", stale)
        conn.executemany("DELETE FROM bt_runs WHERE run_id = ?", stale)
    return len(stale)


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, else ``None`` (never an invented 0)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _connect_rw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    for statement in _SCHEMA:
        conn.execute(statement)
    return conn


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open an existing store read-only (raises ``sqlite3.Error`` if absent)."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def cpcv_defaults() -> dict[str, Any]:
    """Return the CPCV splitter parameters the legacy ``validate`` route uses."""
    # pylint: disable-next=import-outside-toplevel  # keeps numpy off the import path
    from openbb_backtest.validation.cpcv import cpcv

    params = inspect.signature(cpcv).parameters
    return {
        "n_groups": params["n_groups"].default,
        "n_test_groups": params["n_test_groups"].default,
        "embargo": params["embargo"].default,
    }


def run_id_for(result: BacktestResult) -> str:
    """Deterministic id: the same config and equity curve give the same run."""
    digest = hashlib.sha256()
    digest.update(result.config.model_dump_json().encode("utf-8"))
    for point in result.equity_curve:
        digest.update(f"{point.date.isoformat()}={point.equity}".encode())
    return "BT-" + digest.hexdigest()[:10]


def record_run(
    result: BacktestResult,
    *,
    price_basis: Mapping[str, str] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> str:
    """Persist one finished run and its equity curve; return its ``run_id``.

    ``price_basis`` is the bundle's per-symbol basis (#1385); ``None`` stores
    it as unknown. Re-recording the same run replaces it (idempotent).
    """
    run_id = run_id_for(result)
    config = result.config
    provenance = result.provenance
    recorded = (now or datetime.now(timezone.utc)).isoformat()
    metrics = {k: _finite(v) for k, v in result.metrics.model_dump().items()}
    basis = (
        json.dumps({str(k): str(v) for k, v in sorted(price_basis.items())})
        if price_basis
        else None
    )
    conn = _connect_rw(path or store_path())
    try:
        with conn:  # one transaction
            conn.execute("DELETE FROM bt_equity WHERE run_id = ?", (run_id,))
            conn.execute(
                "INSERT OR REPLACE INTO bt_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    recorded,
                    config.strategy,
                    provenance.strategy_review if provenance else None,
                    provenance.backend if provenance else None,
                    result.engine_used,
                    config.start.isoformat(),
                    config.end.isoformat(),
                    len(config.universe),
                    str(config.initial_cash),
                    basis,
                    json.dumps(metrics, sort_keys=True),
                    _config_sha(config),
                ),
            )
            conn.executemany(
                "INSERT INTO bt_equity VALUES (?,?,?,?)",
                [
                    (run_id, seq, point.date.isoformat(), str(point.equity))
                    for seq, point in enumerate(result.equity_curve)
                ],
            )
            pruned = _prune(conn, max_runs())
    finally:
        conn.close()
    logger.info(
        "backtest-run-store: recorded run=%s points=%d pruned=%d",
        run_id,
        len(result.equity_curve),
        pruned,
    )
    return run_id


def record_validation(
    run_id: str,
    report: ValidationReport,
    *,
    is_sharpes: Sequence[float | None] | None = None,
    cpcv_params: Mapping[str, Any] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> None:
    """Persist a validation report for ``run_id`` (one row per method).

    Folds keep their OOS Sharpe; ``is_sharpes`` adds in-sample Sharpe per fold
    when the caller has it, otherwise IS stays unknown. A CPCV report records
    its splitter parameters (the route defaults unless ``cpcv_params``).
    """
    if report.method not in METHODS:
        raise ValueError(f"unsupported validation method {report.method!r}")
    split = (cpcv_params or cpcv_defaults()) if report.method == "cpcv" else {}
    is_list = list(is_sharpes or [])
    recorded = (now or datetime.now(timezone.utc)).isoformat()
    conn = _connect_rw(path or store_path())
    try:
        with conn:  # one transaction
            if (
                conn.execute(
                    "SELECT 1 FROM bt_runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                raise KeyError(f"unknown run {run_id}")
            conn.execute(
                "DELETE FROM bt_folds WHERE run_id = ? AND method = ?",
                (run_id, report.method),
            )
            conn.execute(
                "INSERT OR REPLACE INTO bt_validations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    report.method,
                    recorded,
                    _finite(report.pbo),
                    _finite(report.deflated_sharpe),
                    report.dsr_undefined_reason,
                    _finite(report.min_backtest_length_years),
                    _finite(report.oos_metrics.sharpe),
                    str(report.verdict),
                    json.dumps(report.thresholds, sort_keys=True),
                    split.get("n_groups"),
                    split.get("n_test_groups"),
                    split.get("embargo"),
                ),
            )
            conn.executemany(
                "INSERT INTO bt_folds VALUES (?,?,?,?,?,?)",
                [
                    (
                        run_id,
                        report.method,
                        fold.fold,
                        fold.path_id,
                        _finite(is_list[i]) if i < len(is_list) else None,
                        _finite(fold.metrics.sharpe),
                    )
                    for i, fold in enumerate(report.folds)
                ],
            )
    finally:
        conn.close()
    logger.info(
        "backtest-run-store: recorded validation run=%s method=%s folds=%d",
        run_id,
        report.method,
        len(report.folds),
    )


# ---------------------------------------------------------------------------
# Route hooks: the run and validate routes record what they just computed.
# Best effort: a store failure is logged (type only) and never fails a run.
# ---------------------------------------------------------------------------

_STORE_ERRORS = (sqlite3.Error, OSError, ValueError, KeyError)


def run_for_config(config: Any, path: Path | None = None) -> str | None:
    """Newest stored ``run_id`` whose config matches ``config``, else ``None``."""
    target = path or store_path()
    if not target.is_file():
        return None
    with closing(connect_ro(target)) as conn:
        row = conn.execute(
            "SELECT run_id FROM bt_runs WHERE config_sha256 = ?"
            " ORDER BY recorded_at DESC, run_id LIMIT 1",
            (_config_sha(config),),
        ).fetchone()
    return row["run_id"] if row else None


def record_completed_run(
    result: BacktestResult, provider: str | None = None
) -> str | None:
    """Record a run the ``run`` route just finished; ``None`` if not recorded."""
    try:
        basis = bundle_basis(provider) if provider else None
        return record_run(result, price_basis=basis)
    except _STORE_ERRORS as exc:
        logger.warning("backtest-run-store: run not recorded (%s)", type(exc).__name__)
        return None


def record_completed_validation(config: Any, report: ValidationReport) -> str | None:
    """Record a legacy ``validate`` report against the stored run of ``config``.

    A validation is linked to the newest stored run with the same config; when
    no such run was recorded the report is not stored (no orphan rows).
    """
    try:
        run_id = run_for_config(config)
        if run_id is None:
            logger.info(
                "backtest-run-store: validation not recorded (no stored run for"
                " this config) method=%s folds=%d",
                report.method,
                len(report.folds),
            )
            return None
        record_validation(run_id, report)
        return run_id
    except _STORE_ERRORS as exc:
        logger.warning(
            "backtest-run-store: validation not recorded (%s)", type(exc).__name__
        )
        return None


# ---------------------------------------------------------------------------
# Read side (read-only connections; used by the Backtest lab widgets)
# ---------------------------------------------------------------------------


def basis_label(raw: str | None) -> str:
    """Summarise a stored per-symbol price basis; ``unknown`` when not recorded."""
    if not raw:
        return "unknown"
    try:
        bases = json.loads(raw)
    except ValueError:
        return "unknown"
    if not isinstance(bases, dict) or not bases:
        return "unknown"
    counts: dict[str, int] = {}
    for value in bases.values():
        counts[str(value)] = counts.get(str(value), 0) + 1
    if len(counts) == 1:
        return next(iter(counts))
    return "mixed (" + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + ")"


def read_runs(path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Newest stored runs with metrics (``None`` metrics stay ``None``)."""
    with closing(connect_ro(path)) as conn:
        rows = conn.execute(
            "SELECT * FROM bt_runs ORDER BY recorded_at DESC, run_id LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for row in rows:
        metrics = json.loads(row["metrics"])
        out.append(
            {
                "run_id": row["run_id"],
                "strategy": row["strategy"],
                "review": row["strategy_review"] or "unknown",
                "backend": row["backend"] or "unknown",
                "period": f"{row['start']} to {row['end']}",
                "symbols": row["symbols"],
                "price_basis": basis_label(row["price_basis"]),
                "cagr": metrics.get("cagr"),
                "vol": metrics.get("volatility"),
                "mdd": metrics.get("max_drawdown"),
                "sharpe": metrics.get("sharpe"),
                "recorded_at": row["recorded_at"],
            }
        )
    return out


def read_equity(path: Path, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Equity curves for ``run_ids``: dates, equity values and the price basis."""
    out: dict[str, dict[str, Any]] = {}
    with closing(connect_ro(path)) as conn:
        for run_id in run_ids:
            head = conn.execute(
                "SELECT price_basis FROM bt_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if head is None:
                continue
            points = conn.execute(
                "SELECT date, equity FROM bt_equity WHERE run_id = ? ORDER BY seq",
                (run_id,),
            ).fetchall()
            out[run_id] = {
                "price_basis": basis_label(head["price_basis"]),
                "dates": [p["date"] for p in points],
                "equity": [p["equity"] for p in points],
            }
    return out


def read_validations(path: Path, method: str | None = None) -> list[dict[str, Any]]:
    """Return stored validation rows (newest first), optionally for one method."""
    query = (
        "SELECT v.*, r.strategy FROM bt_validations v JOIN bt_runs r"
        " ON r.run_id = v.run_id"
    )
    args: tuple[Any, ...] = ()
    if method:
        query += " WHERE v.method = ?"
        args = (method,)
    query += " ORDER BY v.recorded_at DESC, v.run_id"
    with closing(connect_ro(path)) as conn:
        rows = conn.execute(query, args).fetchall()
        out = []
        for row in rows:
            folds = conn.execute(
                "SELECT fold, path_id, is_sharpe, oos_sharpe FROM bt_folds"
                " WHERE run_id = ? AND method = ? ORDER BY fold",
                (row["run_id"], row["method"]),
            ).fetchall()
            item = dict(row)
            item["thresholds"] = json.loads(row["thresholds"])
            item["folds"] = [dict(f) for f in folds]
            out.append(item)
    return out


def expected_cpcv_folds(n_groups: int | None, n_test_groups: int | None) -> int | None:
    """``C(n, k)`` CPCV folds, or ``None`` when the split is not recorded."""
    if n_groups is None or n_test_groups is None:
        return None
    return comb(int(n_groups), int(n_test_groups))


# ---------------------------------------------------------------------------
# Bundle price basis (#1385)
# ---------------------------------------------------------------------------


def bundle_basis(provider: str) -> dict[str, str] | None:
    """Per-symbol price basis the feed's bundle recorded (#1385), if any."""
    # pylint: disable-next=import-outside-toplevel
    from openbb_backtest.settings import DEFAULT_SETTINGS

    meta_path = Path(DEFAULT_SETTINGS.bundle_root) / provider / "metadata.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    basis = (meta.get("extra") or {}).get("price_basis")
    return basis if isinstance(basis, dict) and basis else None

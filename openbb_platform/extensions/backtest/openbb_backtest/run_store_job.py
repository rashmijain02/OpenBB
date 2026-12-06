"""Backtest job: run, validate and record into the run store (#1512).

``python -m openbb_backtest.run_store_job SPEC.json`` runs one config, its
requested validations, and records them. Never reached from a widget GET. Kept
apart from :mod:`openbb_backtest.run_store` so the routes can import the store
without an import cycle.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openbb_backtest.models import BacktestConfig
from openbb_backtest.router_helpers import resolve_provider
from openbb_backtest.routers import run_router, validate_router
from openbb_backtest.run_store import bundle_basis, record_run, record_validation


def run_and_record(spec: Mapping[str, Any], path: Path | None = None) -> str:
    """Run ``spec`` (config, strategy_params, validate methods) and store it."""
    config = BacktestConfig.model_validate(spec["config"])
    params = spec.get("strategy_params") or None
    provider = resolve_provider(spec.get("provider"))
    result = run_router.execute_run(config, strategy_params=params, provider=provider)
    run_id = record_run(result, price_basis=bundle_basis(provider), path=path)
    for method in spec.get("validate") or ():
        report = asyncio.run(
            validate_router.validate(
                config, method=method, strategy_params=params, provider=provider
            )
        ).results
        record_validation(run_id, report, path=path)
    return run_id


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``python -m openbb_backtest.run_store SPEC.json``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "spec", type=Path, help="JSON: config, strategy_params, validate"
    )
    args = parser.parse_args(argv)
    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    print(run_and_record(spec))  # noqa: T201
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

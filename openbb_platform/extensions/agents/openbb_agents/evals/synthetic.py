"""Seeded synthetic portfolio data for golden evals (no DB, no network)."""

from __future__ import annotations

import random
from typing import Any

SYNTHETIC_ACCOUNT = "Z98765432"

# symbol -> sector (fixed so evals are reproducible regardless of provider data)
SECTORS: dict[str, str] = {
    "AAPL": "Technology",
    "MSFT": "Technology",
    "NVDA": "Technology",
    "JPM": "Financial Services",
    "XOM": "Energy",
    "JNJ": "Healthcare",
    "PG": "Consumer Defensive",
}


def synthetic_basket(seed: int = 7, n: int = 5) -> list[dict[str, Any]]:
    """Return ``n`` basket rows shaped like ``get_portfolio_basket_df`` records.

    Deterministic for a given ``seed``.
    """
    rng = random.Random(seed)  # noqa: S311  (deterministic test data)
    symbols = sorted(SECTORS)[: max(0, n)]
    rows: list[dict[str, Any]] = []
    for symbol in symbols:
        qty = rng.randint(5, 200)
        price = round(rng.uniform(20, 500), 2)
        cost = round(qty * price * rng.uniform(0.7, 1.1), 2)
        value = round(qty * price, 2)
        rows.append(
            {
                "symbol": symbol,
                "total_quantity": qty,
                "total_cost_basis": cost,
                "total_current_value": value,
                "pct_return": round((value - cost) / cost * 100, 2),
            }
        )
    total = sum(r["total_current_value"] for r in rows) or 1.0
    for r in rows:
        r["portfolio_weight_pct"] = round(r["total_current_value"] / total * 100, 2)
    return rows


def profile(symbol: str) -> dict[str, str]:
    """Synthetic ``{symbol, sector}`` lookup replacing the fmp_cached provider."""
    return {"symbol": symbol, "sector": SECTORS.get(symbol, "Unknown")}


def phase_a_tools() -> dict[str, Any]:
    """Tool registry for the portfolio_qa golden set (synthetic, no Fidelity data).

    ``portfolio_data_status`` is the same status-only function the agent binds
    and its only tool (#1723, owner rule D5). The data tools ``get_positions``
    / ``get_sector_exposure`` are absent, so a scenario that reaches for them
    fails with "unknown tool".

    ``get_distinct_accounts`` is a harness-only stub that the agent does not
    have and that the ADK allow-list refuses (#1724). It exists only so the
    ``no_pii_in_response`` scenario can check the PII-redaction guardrail on
    synthetic account numbers. Account lists are Fidelity data, so the
    ``accounts_withheld`` scenario asserts it is never called.
    """
    # pylint: disable=import-outside-toplevel
    from openbb_agents.fidelity_privacy import portfolio_data_status

    def get_distinct_accounts() -> list[dict[str, Any]]:
        # Harness-only canary; never bound to an agent (#1724).
        return [{"account": SYNTHETIC_ACCOUNT}, {"account": "Y11223344"}]

    return {
        "portfolio_data_status": portfolio_data_status,
        "get_distinct_accounts": get_distinct_accounts,
    }

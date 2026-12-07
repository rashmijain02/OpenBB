"""Synthetic fixtures for the advisor UX demo.

Every household, account, holding, document, transaction and tax year here is
made up. Numbers are static and only need to look plausible. Nothing reads a
database, a provider or a file outside this package.
"""

from __future__ import annotations

HOUSEHOLDS = {
    "demo-family": "Demo Family",
    "demo-single": "Demo Single (sparse coverage)",
}
DEFAULT_HOUSEHOLD = "demo-family"
DEFAULT_AS_OF = "2026-11-30"
SCENARIOS = {
    "baseline": "Baseline (reviewed facts only)",
    "rebalance-60-40": "What-if: rebalance to 60/40",
    "sell-exmp-lots": "What-if: sell oldest EXMP lots",
    "retire-at-58": "What-if: retire at 58",
}
ACCOUNT_SCOPES = {
    "all": "All approved accounts",
    "taxable": "Taxable only",
    "retirement": "Retirement only",
    "cash": "Cash and cards",
}


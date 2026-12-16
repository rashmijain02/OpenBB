"""Synthetic fixtures for the advisor UX demo.

Every household, account, holding, document, transaction and tax year here is
made up. Numbers are static and only need to look plausible. Nothing reads a
database, a provider or a file outside this package.
"""

from __future__ import annotations

# The header's households come from the owner configuration (#1535,
# trust.py); these synthetic ones remain for the DEMO (mock) assistant only.
HOUSEHOLDS = {
    "demo-family": "Demo Family",
    "demo-single": "Demo Single (sparse coverage)",
}
DEFAULT_HOUSEHOLD = "demo-family"
DEFAULT_AS_OF = "2026-11-30"
# Header scenarios: Baseline only until scenarios are configured (#1535).
SCENARIOS = {
    "baseline": "Baseline (reviewed facts only)",
}
ACCOUNT_SCOPES = {
    "all": "All approved accounts",
    "taxable": "Taxable only",
    "retirement": "Retirement only",
    "cash": "Cash and cards",
}


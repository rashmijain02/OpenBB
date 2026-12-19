# portfolio_utils

Portfolio-adjacent ad-hoc utilities — brokerage import, ETF/13F ingest, quant-strategy scraper.

Rehomed from the top-level `Tools/` directory in [gh-1628](https://github.com/rashmijain02/OpenBB/issues/460). Nothing about the scripts themselves changed; only the package location, the import path in tests, and the sys.path bootstrap in the tests moved.

## Install

```bash
pip install -e openbb_platform/tools/portfolio_utils
```

## Scripts (flat modules under `portfolio_utils/`)

| Script | Purpose |
|---|---|
| `build_sp500_constituents.py` | Build S&P 500 constituent snapshot |
| `enrich_cusip_figi.py` | CUSIP → FIGI enrichment via OpenFIGI |
| `export_basket_weight_comparison.py` | Compare basket weights vs benchmark |
| `fetch_position_history.py` | Collect brokerage position history |
| `ingest_sec_13f.py` | 13F filings ingest |
| `load_espp_plan.py` | ESPP plan calculator |
| `mortgage_amortization.py` | Mortgage amortization schedule |
| `parse_fidelity_positions.py` | Parse Fidelity Positions CSV |
| `populate_cusip_map.py` | Build CUSIP map |
| `populate_market_holidays.py` | Populate market holidays table |
| `refresh_cusip_figi.py` | Age-based FIGI refresh (#12) |
| `enrich_nport_isin_tickers.py` | N-PORT ISIN -> ticker via OpenFIGI (#66) |
| `refresh_etf_holdings_cache.py` | Refresh ETF holdings cache |
| `share_cost_basis.py` | Cost-basis helpers |

## Sub-package

- `portfolio_utils/quant_scraper/` — TOML-configured quant strategy scraper (see [`quant_scraper/config.toml`](portfolio_utils/quant_scraper/config.toml)).

## Scheduler wrappers

`scheduler/` holds two PowerShell wrappers that operators run via Windows Task Scheduler:

- `run_fetch_position_history.ps1`
- `run_refresh_etf_holdings_cache.ps1`

Both wrappers hard-code the tool path. **After moving to `portfolio_utils/`, an operator that already had these registered under `Tools/` must update the scheduled task to the new path.**

## Synthetic demo database (#1686)

`portfolio_db/demo_seed.py` fills a **separate, synthetic-only** pair of schemas,
`openbb_portfolio_demo` and `openbb_snaptrade_cache_demo`, so the advisor
Workspace, the read API and the mirror status API can be shown end to end. It
never touches `openbb_portfolio`, the source mirror or the FMP cache.

It runs the real migrations in the runbook's order, then writes through the real
code paths (connector control, mirror repository, owner decisions, snapshot and
activity publishers, erasure service, auto-publish policy), so every trigger and
fence applies. The data: one demo owner with a SnapTrade-sourced brokerage
account (two positions generations, a balance, activities with one correction
and one cancellation, an auto-publish policy) and a CSV-sourced IRA; a second
demo owner whose SnapTrade connector is disconnected and erased. Values are
round numbers over a fixed ticker basket (AAPL, MSFT, VTI, BND, SPY); labels
are fake (`Demo Brokerage ****0001`).

Guards: schema names must end in `_demo` and must not name a live schema; the
host must be loopback or the exact `--allow-host` value; the password comes only
from `--password-file` or `PDP_DEMO_DB_PASSWORD` and is never printed; the
tombstone ledger (`--ledger`, absolute) must have `demo` in its file name. Run
it as an admin account of a throwaway server (it creates the schemas and the
triggers).

```bash
cd openbb_platform/tools/portfolio_utils
python -m portfolio_utils.portfolio_db.demo_seed --dry-run          # counts only
python -m portfolio_utils.portfolio_db.demo_seed --port <port> --user root \
    --password-file <pw-file> --ledger <abs-dir>/erasure.demo.ledger
```

A re-run on a seeded database writes nothing. `--reset` drops and recreates both
demo schemas and the demo ledger. The last lines print row counts and the demo
owner id.

Point the Workspace backend at the demo schemas with a read-only demo user
(never a live user or the live schema names):

```sql
CREATE USER 'pdp_demo_reader'@'<app-host>' IDENTIFIED BY '<random>';
GRANT SELECT ON openbb_portfolio_demo.* TO 'pdp_demo_reader'@'<app-host>';
GRANT SELECT ON openbb_snaptrade_cache_demo.* TO 'pdp_demo_reader'@'<app-host>';
```

Use the specific host the Workspace backend connects from; never `%`.

Then set `PDP_PORTFOLIO_DB_NAME=openbb_portfolio_demo` (and `HOST/PORT/USER/
PASSWORD` for that user), `PDP_READ_API_OWNER_ID=<demo owner id>`,
`PORTFOLIO_WIDGETS_CANONICAL=1` (optional: see below), and for the mirror status API
`PDP_MIRROR_DB_NAME=openbb_snaptrade_cache_demo`. The reader settings accept
exactly these two demo names besides the live ones.

The advisor widgets (`adv_ov_kpis`, `adv_ov_networth`, `adv_ov_coverage`,
`adv_acct_kpis`) read canonical by default (#1692): with
`IMPORT_WIZARD_ADVISOR_CANONICAL` unset they use these settings whenever any of
them is present (incomplete settings answer 503). Without any of them they
show the legacy register labelled `cache_state=not_configured`. The documented
fallback is `IMPORT_WIZARD_ADVISOR_CANONICAL=legacy` (or `0`), which serves the
legacy register exactly as before. Canonical rows carry the shared freshness
class, `cache_state`, `warnings` and, for an empty state, one `state_message`.

The `portfolio_*` widgets follow the same rule (#1729):
`PORTFOLIO_WIDGETS_CANONICAL` unset or `auto` serves canonical whenever any
`PDP_PORTFOLIO_DB_*` or `PDP_READ_API_OWNER_ID` setting is present (incomplete
settings answer 503, never legacy); `1`/`true`/`on` requires canonical;
`0`/`false`/`off`/`legacy` serves the legacy tables as before; any other value
is read as `on` (fail closed). The MCP inventory is unchanged (no `/portfolio/`
route is composed in any profile, #1689).

Deploy note (#1729): this change flips a default. A host that has any PDP
setting and leaves `PORTFOLIO_WIDGETS_CANONICAL` unset now serves all seven
`portfolio_*` widgets from canonical on restart (503/403 if the settings are
incomplete or the owner token is missing), with AI retrieval disabled for them.
Until the visible PDP settings have been checked on the target host, pin BOTH
`IMPORT_WIZARD_ADVISOR_CANONICAL=legacy` and `PORTFOLIO_WIDGETS_CANONICAL=legacy`
there; switching either needs owner approval. The code does not change deploy
files (`deploy/docker` sets neither flag). Known gap:
the advisor history chart still reads the store in-process (`pm_canonical` as
`pdp_reader`). The read API now serves the same canonical positions-history
series at `GET /api/v1/portfolio/positions/history` (#1770: token-gated, owner
from the token binding, rolled-away #1659 and erased #1658 generations left
out, restricted for every MCP profile), but the chart does not call it yet. Live test:
`tests/portfolio_db/test_demo_seed_live.py` (throwaway MySQL, `PDP_DDL_SMOKE_*`).

## Docs

Per-tool specs, design docs, and run logs live under `docs_orig/` (verbatim carryover from `Tools/docs/`).

## Tests

```bash
.venv_portfolio/Scripts/python.exe -m pytest openbb_platform/tools/portfolio_utils/tests -v
```

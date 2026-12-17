# OpenBB snaptrade_cached provider (DB-only)

Read-only access to brokerage facts (Fidelity via SnapTrade) that the
reconciliation pipeline has already accepted into the local canonical
database `openbb_portfolio` (#1562, part of #1540).

- **DB-only.** Every fetcher reads through the canonical read service
  (`portfolio_utils.portfolio_db.read_api`) as the `pdp_reader` role. It never
  imports the worker-only SnapTrade adapter, holds no SnapTrade credentials and
  never calls SnapTrade, a broker or FMP.
- **Cache states, not live calls.** Each result carries `cache_state` in
  `extra["results_metadata"]`: `hit`, `stale`, `verified-empty`, `miss`,
  `unsupported`. A miss or `unsupported` returns no rows (`None`, not "0
  holdings"); an unreachable or unconfigured store raises
  `SnapTradeCachedError` with `cache_state="unavailable"`. `live`, `refresh`,
  `provider`, `source` and `upstream` parameters are refused.
- **Private/no-model.** Every row and result is labelled
  `privacy_classification="private_no_model"` with its source lineage, and
  every read records that lineage (`portfolio_utils.ai_privacy`).
  `openbb_snaptrade_cached.capability_policy` declares the policy per model.
- **Not exposed by default.** The models are provider-specific (no shared
  standard route), no core router is registered, and the MCP
  `capability_policy.json` denies the provider and the reserved
  `/api/v1/snaptrade_cached/` namespace for every profile.

## Models

| Model | Query |
|---|---|
| `SnapTradeCachedAccounts` | `limit`, `cursor` |
| `SnapTradeCachedPositions` | `account_id`, `as_of`, `limit`, `cursor` |
| `SnapTradeCachedBalances` | `account_id`, `as_of`, `limit`, `cursor` |
| `SnapTradeCachedActivities` | `account_id`, `start_date`, `end_date`, `limit`, `cursor` |

Money values are `Decimal`; each value has a `<name>_state`
(`value`/`null`/`absent`/`unsupported`), so zero, null, missing and
unsupported stay distinct.

## Configuration

Reader settings, all required, no fallback to `DB_*`, `MYSQL_*` or
`user_settings.json`: `PDP_PORTFOLIO_DB_HOST`, `PDP_PORTFOLIO_DB_PORT`,
`PDP_PORTFOLIO_DB_USER`, `PDP_PORTFOLIO_DB_PASSWORD`,
`PDP_PORTFOLIO_DB_NAME` (must be `openbb_portfolio`), plus the single owner
`PDP_READ_API_OWNER_ID` (UUID).

```python
import asyncio
from openbb_snaptrade_cached.models.positions import SnapTradeCachedPositionsFetcher

out = asyncio.run(SnapTradeCachedPositionsFetcher.fetch_data({"account_id": "<uuid>"}))
out.metadata["cache_state"], out.result
```

# Contract: restricted source-mirror read API (FS-020, #1561)

Code: `openbb_platform/tools/portfolio_utils/portfolio_utils/snaptrade_cache/read_api/`.
Serve with `python -m portfolio_utils.snaptrade_cache.read_api` (binds `127.0.0.1`, port
`PDP_MIRROR_API_PORT`, default 8791). Not mounted in the OpenBB platform API, so MCP never
inventories it.

## Principal and configuration

| Setting | Meaning |
|---|---|
| `PDP_MIRROR_DB_HOST/PORT/USER/PASSWORD/NAME` | `pdp_mirror_reader` login; all required, no `DB_*`/`MYSQL_*`/`PDP_PORTFOLIO_DB_*` fallback; `NAME` must be `openbb_snaptrade_cache` |
| `PDP_MIRROR_DB_TLS` / `PDP_MIRROR_DB_TLS_CA` | `required` (default), `verify` (with a CA bundle) or `disabled` (loopback host only); #1610 |
| `PDP_MIRROR_API_TOKEN_FILE` or `PDP_MIRROR_API_TOKEN` | bearer secret (file wins), compared in constant time; must differ from the canonical `PDP_READ_API_TOKEN[_FILE]` or the API refuses to serve (503) |
| `PDP_MIRROR_API_OWNER_ID` | the owner the token is bound to (D1) |
| `PDP_MIRROR_API_BINDING_ID` | that owner's `connector_bindings.id`; every query is filtered on it |
| `PDP_MIRROR_API_REF_KEY_FILE` or `PDP_MIRROR_API_REF_KEY` | HMAC key for `account_ref` (file wins, at least 32 bytes, never logged or returned) |

Missing or malformed settings fail closed with `503 not_configured`.

Open owner question for G2: the binding is trusted from configuration. `pdp_mirror_reader` has
no grant on `openbb_portfolio.connector_bindings`, so the API cannot verify in the database that
the binding belongs to the configured owner. Granting that access is deliberately not done here.

Open owner question for G2: the FS-010 grants give `pdp_mirror_reader` SELECT on every typed mirror
table and all of `source_sync_runs` (including `scope`), broader than this API reads; narrowing them
is left to G2.

## Routes (GET only)

| Route | `data` |
|---|---|
| `/api/v1/broker-cache/capabilities` | latest observed revision per account/resource: `account_ref`, `resource`, `observed_revision`, `support_state`, `supported_fields` (identifier-shaped names only), `history_limit_days`, `evidence_kind`, `evidence_at` |
| `/api/v1/broker-cache/coverage[?resource=]` | coverage records newest first: windows (sentinel = `null`), returned range, `state`, `complete_through`, `page_count`, `initial_sync_state`, `receipt_id`, `sync_run_id`, `error_class`, `recorded_at` |
| `/api/v1/broker-cache/sync-status` | sync runs newest first: `id`, `requested_by`, `state`, `attempts`, `policy_epoch`, allowlisted integer `counters`, `error_class`, timestamps. `meta.summary`: provider, `read_only=true`, per-state counts, `last_successful_retrieval_at` (#1695; `last_success_at` kept one release as a deprecated alias) |
| `/api/v1/broker-cache/receipts/{id}` | one snapshot batch: resource, `account_ref`, run id, as-of/retrieved/committed times, `completion_state`, page and row counts, schema/adapter versions, `has_payload_set` |

Pages: `limit` 1..500 (default 100), opaque scope-bound `cursor`.

## Envelope and privacy

- PRD 13.6 envelope (`data`, `pagination`, `cache_state`, `meta`, `errors`, `warnings`) on every
  status, `meta.privacy_classification=private_no_model`, lineage `openbb_snaptrade_cache`,
  `meta.authority=source_mirror`, `meta.acceptance=unaccepted` (PRD 13.7), `Cache-Control:
  private, no-store`.
- `cache_state`: `hit`, `miss` (empty first page), `unavailable` (store unreadable, retryable
  `503`, `Retry-After: 30`). Unknown, foreign or malformed receipt ids are one `404 not found`.
- Never returned: payloads, ciphertext, payload/content hashes, scope JSON, binding ids, provider
  account ids (replaced by `account_ref`, a domain-separated HMAC-SHA-256 of binding and remote
  id under the server-side ref key: stable while the key is unchanged, not confirmable without
  it; rotating the key changes every ref),
  balances, positions, transactions, orders or lots. Free-text error classes collapse to `other`.
- No payload route exists; raw evidence needs the separate `pdp_payload_reader` role. `live`,
  `refresh`, `provider`, `payload`, `decrypt` and similar parameters are rejected with `400`.
- No upstream call on any path; the package never imports `portfolio_utils.snaptrade`.

# PRD: Kite Cached Indian-Markets Provider

**Status:** Draft / Proposal for review  
**Tracking:** [#1263 (Kite cached Indian-market provider: PRD and delivery roadmap)](https://github.com/rashmijain02/OpenBB/issues/1263)  
**Target:** OpenBB Platform provider, local data services, and OpenBB Workspace widgets  
**Proposed provider ID:** `kite_cached`  
**Source API:** Zerodha Kite Connect v3  
**Primary database:** MySQL 8, isolated Kite schema/tables  
**Initial operating mode:** Read-only, private, single-operator deployment  
**Companion plan:** [Kite cached delivery plan](../planning/kite-cached-indian-markets-project-plan.md)

## 1. Executive summary

This PRD proposes a read-only Indian-market data integration for OpenBB based
on Zerodha Kite Connect. It will provide durable, provenance-aware access to
NSE and BSE instruments, historical candles, quote snapshots, and selected
private account views through OpenBB APIs and Workspace widgets.

The product should reuse the successful database-first principles of
`fmp_cached`:

1. Read suitable data from MySQL before making a provider request.
2. Detect missing or stale ranges instead of repeatedly downloading complete
   datasets.
3. Persist successful upstream responses with their source and observation
   timestamps.
4. Return explicit errors when authentication, entitlement, or source data is
   unavailable.

It must not copy FMP-specific assumptions. Kite uses daily user authentication,
exchange-scoped instrument identities, expiring derivatives, rate-limited
market-data APIs, and contractual restrictions on redistribution. Therefore,
`kite_cached` will have independent credentials, schemas, freshness rules,
instrument history, operational controls, and runbooks.

The first releasable product is deliberately narrow:

- NSE and BSE cash-market instrument discovery;
- daily and supported intraday OHLCV history;
- quote/OHLC/LTP snapshots;
- read-only OpenBB endpoints and Workspace widgets;
- local private storage and clear freshness/provenance indicators.

Live streaming, derivatives, and private brokerage holdings/positions are
separate later phases. Order placement, modification, cancellation, GTT
mutation, and automated trading are explicitly out of scope.

## 2. Problem statement

The current system has a broad US/global financial-data cache through FMP but
does not have a first-class, broker-backed Indian-market source. This creates
several gaps:

- Indian symbols and exchanges do not have a canonical local instrument
  master.
- Historical and intraday requests cannot be served with predictable local
  performance or incremental refresh.
- Workspace lacks source-specific Indian-market quote, history, and market
  status views.
- Private Zerodha portfolio data cannot be joined safely to the existing
  analytics system.
- Instrument-token reuse and expiring derivatives make naive symbol/token
  storage unsafe.
- Daily Kite authentication is incompatible with unattended assumptions used
  by static API-key providers.

The product must solve those gaps without presenting Kite as a fundamentals
replacement for FMP and without enabling prohibited data redistribution or
unreviewed trading automation.

## 3. Users and primary jobs

### 3.1 Primary user

A private OpenBB operator with:

- an active Zerodha account;
- Kite Connect credentials and appropriate subscription/entitlements;
- a configured local MySQL instance;
- an existing local OpenBB Platform and Workspace deployment.

### 3.2 User jobs

1. Search canonical NSE/BSE instruments without remembering numeric tokens.
2. Request historical candles and receive cached data when complete.
3. Incrementally fill missing historical ranges within Kite limits.
4. Inspect current quote snapshots with source time, observation time, and
   staleness.
5. Build Indian-market watchlists and charts in Workspace.
6. Reauthenticate visibly when the Kite session expires.
7. Diagnose missing data as authentication, entitlement, rate-limit,
   instrument, market-session, or upstream availability problems.
8. Optionally inspect private holdings and positions in a later gated phase,
   without exposing account PII in public APIs, logs, screenshots, or issues.

## 4. Goals

### G1. Canonical instrument identity

Maintain a daily, queryable instrument master with stable internal identities
and complete exchange/segment metadata.

### G2. Durable historical market data

Persist daily and supported intraday OHLCV candles, plus open interest where
available, using incremental range acquisition and idempotent upserts.

### G3. Explicit freshness and provenance

Every response must identify its source, exchange, interval, data timestamp,
local observation timestamp, and whether it is fresh, stale, partial, or
cache-only.

### G4. Safe daily authentication

Support the documented browser redirect and server-side token exchange without
embedding `api_secret` or access tokens in frontend bundles.

### G5. OpenBB-native access

Expose Indian-market data through standard OpenBB models where contracts align,
and provider-specific models where Kite semantics cannot be represented
faithfully.

### G6. Useful Workspace experience

Provide discoverable read-only widgets for instrument search, historical
charts, quote snapshots, market status, data freshness, and synchronization
health.

### G7. Operational reliability

Provide bounded retries, rate limiting, gap detection, reconciliation,
observability, backups, and safe recovery without silent success fallbacks.

### G8. Regulatory and contractual restraint

Keep the initial deployment private and read-only; do not imply rights to
redistribute live data or automate order execution.

## 5. Non-goals

The following are not part of the initial product:

- order placement, modification, cancellation, baskets, GTT mutation, or
  trade automation;
- public or multi-tenant redistribution of Kite market data;
- virtual/mock trading using Kite live market data;
- replacing FMP for company fundamentals, analyst estimates, filings, news,
  ownership, or broad corporate-action research;
- silently automating TOTP, scraping Kite login, storing user passwords, or
  bypassing the documented login flow;
- manufacturing adjusted historical series without a documented source;
- claiming complete expired-options history from the current instrument dump;
- using instrument token as a permanent natural key;
- mixing Kite records into FMP tables;
- providing production brokerage infrastructure or regulatory approval;
- exposing private holdings, quantities, balances, margins, or order history
  through unauthenticated Workspace endpoints.

## 6. Guiding principles

1. **Read-only first.** Market-data value is delivered before brokerage
   mutation risk is introduced.
2. **Cache is not truth without provenance.** Stored data always retains
   source and freshness metadata.
3. **No silent stale data.** Cache-only fallback is allowed only when the
   response explicitly states that it is stale and why live refresh failed.
4. **Stable identity is composite.** Exchange and trading symbol are the
   provider-recommended lookup identity; dated instrument records preserve
   token history.
5. **Session expiry is a state, not an exception to hide.** A Kite
   `TokenException`/403 transitions the connection to `reauth_required`.
6. **Provider limits shape architecture.** Quote and historical requests are
   centrally scheduled and throttled rather than fired independently by every
   widget.
7. **Private data remains private.** Public issue reports, logs, telemetry,
   screenshots, and standard market-data responses contain no account data.
8. **Implementation phases are separately gated.** Streaming, derivatives,
   account views, and any future trading capability require independent
   approval and acceptance.

## 7. Scope and release boundaries

### 7.1 Release 1: Cash-market foundation

- NSE/BSE cash-equity instrument master;
- instrument search and exact resolution;
- daily and supported intraday historical candles;
- quote, OHLC, and LTP snapshots;
- data-quality and synchronization health endpoints;
- OpenBB provider registration;
- initial Workspace widgets;
- browser-assisted login and session-status workflow;
- MySQL migration, backup, reconciliation, and operator documentation.

### 7.2 Release 2: Streaming quotes

- one centrally managed Kite WebSocket collector;
- subscription registry and bounded reconnect;
- LTP and quote modes;
- latest-tick persistence or approved short-retention store;
- stale-stream detection and Workspace live updates.

Release 2 is not required for Release 1 acceptance.

### 7.3 Release 3: Derivatives

- NFO/BFO/MCX instrument classes as explicitly approved;
- expiry, strike, option type, lot size, and underlying resolution;
- open-interest history where Kite supplies it;
- daily instrument snapshots preserving expired-token history;
- continuous futures behavior represented without claiming options continuity.

### 7.4 Release 4: Private brokerage views

- holdings, positions, funds/margins, trades, and order history as read-only
  account data;
- authenticated local-only routes;
- account-level authorization and data isolation;
- redacted audit events and retention controls.

### 7.5 Future trading

No trading phase is approved by this PRD. It would require a separate PRD,
regulatory review, explicit operator authorization, risk controls, manual
confirmation semantics, kill switches, and independent security/privacy
acceptance.

## 8. Functional requirements

### 8.1 Authentication and connection state

| ID | Requirement |
|---|---|
| AUTH-001 | The system shall initiate authentication only through Kite's documented public login URL. |
| AUTH-002 | The backend shall exchange the short-lived `request_token` using a server-side checksum generated from `api_key`, `request_token`, and `api_secret`. |
| AUTH-003 | The `api_secret`, access token, and request token shall never be embedded in Workspace/browser JavaScript, URLs written to logs, issue comments, or API responses. |
| AUTH-004 | Access tokens shall be stored only in an approved ignored/restricted local secret store. Database storage, if selected, must use application-level encryption and a separately stored key. |
| AUTH-005 | Connection state shall be one of `unconfigured`, `login_required`, `connected`, `reauth_required`, `degraded`, or `disabled`. |
| AUTH-006 | A Kite 403 `TokenException` shall clear the active session, stop authenticated refresh work, and expose `reauth_required`; it shall not trigger credential guessing or automatic browser login. |
| AUTH-007 | The UI shall show the last successful authentication time and the next expected regulatory expiry boundary without displaying a token. |
| AUTH-008 | Callback state shall be single-use, time-bound, and validated to prevent login CSRF. |
| AUTH-009 | The initial product shall support one configured Zerodha account. Multi-account storage must not be inferred from this release. |

### 8.2 Instrument master

| ID | Requirement |
|---|---|
| INST-001 | The system shall download the instrument CSV at most once per configured refresh period, defaulting to one daily refresh near the provider-recommended pre-market time. |
| INST-002 | The raw import shall be parsed into normalized fields including token, exchange token, trading symbol, name, exchange, segment, instrument type, expiry, strike, tick size, and lot size. |
| INST-003 | The active natural key shall use `exchange + tradingsymbol`; instrument token shall not be the sole permanent key. |
| INST-004 | Every import shall be snapshot-dated and retain sufficient history to resolve old tokens and expired contracts. |
| INST-005 | Delisted/expired/missing instruments shall be marked inactive rather than destructively deleted. |
| INST-006 | Search shall support exact exchange-qualified symbols and normalized name/symbol matching. Ambiguous symbols shall return candidates rather than selecting silently. |
| INST-007 | Release 1 shall filter supported scope to NSE/BSE cash equities while retaining rejected-segment counts for audit. |
| INST-008 | Import validation shall reject impossible types, malformed expiries, duplicate active natural keys, and unreasonably incomplete snapshots. |
| INST-009 | A failed or suspicious new snapshot shall not replace the last known-good active snapshot. |

### 8.3 Historical candles

| ID | Requirement |
|---|---|
| HIST-001 | Support Kite intervals documented for historical candles: minute, 3-minute, 5-minute, 10-minute, 15-minute, 30-minute, 60-minute, and day, subject to entitlement and upstream request-window limits verified during implementation. |
| HIST-002 | Persist timestamp, open, high, low, close, volume, optional OI, interval, instrument identity, exchange, source token, source, and ingestion timestamps. |
| HIST-003 | The natural uniqueness key shall prevent duplicate candles for the same instrument identity, interval, and timestamp. |
| HIST-004 | Requests shall check local coverage and fetch only missing eligible ranges. |
| HIST-005 | Range planning shall respect exchange sessions, weekends, configured holidays, current time, and upstream maximum windows. |
| HIST-006 | Returned timestamps shall be timezone-aware. Storage shall use UTC with exchange timezone retained; display shall default to `Asia/Kolkata`. |
| HIST-007 | The service shall not label candles adjusted for splits/dividends unless the source contract supports and verifies that adjustment. |
| HIST-008 | `continuous=1` shall be modeled only for eligible futures/day data and shall not be generalized to cash equities or options. |
| HIST-009 | A range may be `complete`, `partial`, `pending_market_close`, `unavailable`, or `failed`; missing rows shall not automatically be interpreted as exchange holidays. |
| HIST-010 | Upserts shall be idempotent and a repeated identical import shall not change row counts or values beyond permitted ingestion metadata. |
| HIST-011 | Reconciliation shall detect OHLC violations, negative volume/OI, duplicates, timestamp misalignment, impossible session times, and post-fetch gaps. |
| HIST-012 | Partial data may be returned only with machine-readable coverage and warning metadata. |

### 8.4 Quote snapshots

| ID | Requirement |
|---|---|
| QUOTE-001 | Support full quote, OHLC, and LTP snapshots for exchange-qualified symbols. |
| QUOTE-002 | Batch requests shall use provider-supported batching and verify every requested key because absent instruments may be omitted from the response map. |
| QUOTE-003 | Central throttling shall enforce the current quote request limit, with configuration kept below the documented ceiling. |
| QUOTE-004 | Quote records shall include exchange timestamp where supplied, local observed time, fetch status, and age. |
| QUOTE-005 | Default quote cache TTL shall be market-session aware and configurable. A response older than its policy shall be marked stale. |
| QUOTE-006 | Outside market hours, the latest snapshot may be returned with an explicit closed-market/freshness state. |
| QUOTE-007 | No widget shall create its own uncontrolled polling loop against Kite. All quote refreshes shall pass through a shared scheduler/cache. |

### 8.5 OpenBB provider behavior

| ID | Requirement |
|---|---|
| OBB-001 | Register an independent `kite_cached` provider package; do not modify FMP models to recognize Kite. |
| OBB-002 | Reuse OpenBB standard models for equity search, historical prices, and quotes where their contracts preserve Kite semantics. |
| OBB-003 | Add provider-specific models for sync health, authentication state, instrument metadata, and coverage when no standard model fits. |
| OBB-004 | Provider credentials shall use Kite-specific names and shall never alias an FMP credential. |
| OBB-005 | Errors shall distinguish authentication, authorization/entitlement, invalid instrument, rate limit, network/upstream, partial data, and database failure. |
| OBB-006 | Database read failure shall not silently produce a success-shaped empty result. Live fetch fallback, when allowed, must be explicit and observable. |
| OBB-007 | Database write failure after a successful upstream fetch shall be surfaced as a persistence warning/error according to endpoint policy; it shall not be logged as cached success. |
| OBB-008 | All endpoint outputs shall include provider provenance through standard metadata or provider-specific fields. |

### 8.6 Workspace experience

| ID | Requirement |
|---|---|
| UI-001 | Provide an Indian Markets application or coherent widget group discoverable from Workspace. |
| UI-002 | Initial widgets shall include instrument search, quote watchlist, historical chart, market/session status, and Kite sync/connection status. |
| UI-003 | Every price widget shall show source, exchange, last data timestamp, and freshness/staleness. |
| UI-004 | Reauthentication shall be an explicit operator action and shall not request a Zerodha password or TOTP inside Workspace. |
| UI-005 | Widgets shall show actionable errors such as `Reconnect Kite`, `Historical entitlement required`, `Rate limited; retry after …`, or `Instrument inactive`. |
| UI-006 | Initial widgets shall contain no order-entry controls or implied trading actions. |
| UI-007 | Private account widgets, if later enabled, shall be visually and technically separated from general market-data widgets. |

### 8.7 Administration and synchronization

| ID | Requirement |
|---|---|
| OPS-001 | Provide explicit commands/services for schema migration, instrument synchronization, historical backfill, reconciliation, and health verification. |
| OPS-002 | Every mutating maintenance command shall support dry-run or a read-only planning mode where practical. |
| OPS-003 | Backfills shall be resumable with checkpoints and per-range statuses. |
| OPS-004 | Jobs shall use bounded concurrency and shared rate-limit budgets. |
| OPS-005 | Synchronization state shall include job, scope, start/end time, status, rows read/written, cache hits/misses, retries, and sanitized error category. |
| OPS-006 | Operators shall be able to disable upstream calls while retaining cache-only reads. |
| OPS-007 | Operators shall be able to invalidate selected quote snapshots or historical ranges without dropping the full database. |
| OPS-008 | Backup and restore documentation shall cover Kite schemas separately from FMP schemas. |

## 9. Data and persistence requirements

### 9.1 Isolation

Kite data shall use independent tables or a dedicated schema/database selected
during technical design. It may reuse shared, provider-neutral database
utilities only after those utilities are extracted deliberately and tested.
It shall not invoke `fmp_cached`'s 67-table initialization or depend on
`FMP_CACHE_*` environment variables.

### 9.2 Required logical entities

| Entity | Purpose |
|---|---|
| `kite_connection_state` | Non-secret account/provider connection status and authentication timestamps |
| `kite_instrument_snapshot` | One instrument-master import event and validation result |
| `kite_instrument` | Stable internal instrument identity and current lifecycle state |
| `kite_instrument_version` | Snapshot-dated Kite token and contract metadata history |
| `kite_candle` | Durable interval candles with provenance |
| `kite_coverage` | Known historical range state by instrument/interval |
| `kite_quote_snapshot` | Short-retention quote/OHLC/LTP observations |
| `kite_sync_job` | Sanitized operational job ledger |
| `kite_rate_limit_state` | Optional shared limiter state if required across processes |
| `kite_holding_snapshot` | Later private phase only |
| `kite_position_snapshot` | Later private phase only |

### 9.3 Retention

- Instrument versions: retain indefinitely unless contractual review requires
  otherwise; they are needed to resolve expired/reused tokens.
- Historical candles: retain according to private-use entitlement and
  documented operator policy.
- Quote snapshots: default short retention; exact duration decided before
  Release 1 implementation.
- Live ticks: not retained by default in Release 1. Streaming retention requires
  a separate decision.
- Account snapshots: later phase with explicit retention and deletion policy.
- Tokens: never retained in job logs or general market-data tables.

### 9.4 Provenance fields

Every persisted market-data row or batch shall be traceable to:

- provider (`kite`);
- endpoint/data class;
- source instrument token;
- stable internal instrument ID;
- exchange and trading symbol;
- upstream data/event timestamp where available;
- local observation/ingestion timestamp;
- synchronization job ID;
- schema/parser version;
- quality/reconciliation state.

## 10. Rate limiting and acquisition policy

The implementation shall start below the current documented Kite limits:

| API class | Documented limit | Initial internal ceiling |
|---|---:|---:|
| Quotes | 1 request/second | 0.8 request/second, centrally batched |
| Historical candles | 3 requests/second | 2 requests/second |
| Other endpoints | 10 requests/second | 5 requests/second |

These are configuration defaults, not contractual constants. The implementation
must verify current official documentation and SDK behavior before release.

Additional requirements:

- use bounded exponential backoff with jitter for transient failures;
- honor `Retry-After` when supplied;
- do not retry validation/authentication failures as transient errors;
- stop authenticated jobs on `TokenException`;
- share budgets between interactive and background requests;
- reserve capacity for operator requests during backfills;
- record throttling without logging URL credentials or response bodies that
  may contain account information.

## 11. Data-quality rules

### 11.1 Candle invariants

- `low <= open, close <= high`;
- `high >= low`;
- prices are positive for normal traded instruments;
- volume and OI are non-negative;
- timestamps align with requested interval and exchange session;
- uniqueness holds for instrument, interval, and timestamp;
- data is sorted and timezone-aware;
- incomplete current candles are labeled or excluded by endpoint policy.

### 11.2 Coverage rules

Gap detection must distinguish:

- weekends and known exchange holidays;
- pre-listing and post-delisting periods;
- market-session gaps;
- current/incomplete session;
- upstream omissions;
- expired contract/token history limitations;
- actual acquisition failures.

Coverage shall never become `complete` merely because an upstream response was
empty.

### 11.3 Snapshot validation

Instrument snapshot activation requires:

- a plausible nonzero record count;
- no duplicate active exchange/symbol keys;
- required columns present;
- supported exchange counts within configured change tolerance;
- valid data types;
- import completion before active-pointer replacement.

## 12. Security and privacy requirements

1. Secrets remain in ignored/restricted local configuration.
2. The browser receives neither `api_secret` nor access token.
3. Authentication callbacks bind exactly to configured local origins in the
   initial deployment.
4. Callback state is random, time-limited, and single-use.
5. Logs use an allowlist of safe fields and sanitize authorization headers,
   request tokens, access tokens, account IDs, emails, names, balances,
   positions, quantities, and order details.
6. Standard market-data endpoints cannot query private brokerage tables.
7. Private account endpoints require authenticated local access and explicit
   account scope.
8. No credentials or real account data appear in fixtures; tests use synthetic
   records.
9. Database users follow least privilege and separate migration/runtime roles
   where practical.
10. Dependency selection must use reviewed official libraries or a minimal
    documented HTTP client; no unreviewed broker plugins.
11. The release must pass local security and privacy review gates before any
    real account connection.

## 13. Licensing, entitlement, and compliance requirements

- The operator is responsible for an active account and appropriate Kite
  Connect subscription/entitlements.
- Live market data shall not be displayed publicly or redistributed without
  explicit rights.
- The initial deployment is private and intended for the operator's own use.
- Product copy shall not claim exchange approval, SEBI approval, or production
  trading authorization.
- Fully automated trading is outside scope; future work must evaluate Zerodha,
  exchange, and SEBI requirements independently.
- Cached-data retention and derived-data usage require review against current
  Kite terms before Release 1 production use.
- Terms and rate limits must be rechecked at implementation and release time;
  this PRD records current planning assumptions, not legal advice.

## 14. Non-functional requirements

### 14.1 Performance

| ID | Target |
|---|---|
| NFR-P01 | Cached instrument exact lookup p95 under 100 ms locally |
| NFR-P02 | Cached historical query of 10 years daily data for one symbol p95 under 500 ms locally |
| NFR-P03 | Cached 30-day minute query for one symbol p95 under 1 second, subject to row volume |
| NFR-P04 | Cached quote/watchlist endpoint p95 under 300 ms |
| NFR-P05 | Workspace widget initial cached render p95 under 1 second |
| NFR-P06 | Instrument import processes the daily file atomically without blocking normal reads |

### 14.2 Reliability

- idempotent migrations and imports;
- resumable backfills;
- no active snapshot replacement on failed imports;
- bounded retries and concurrency;
- deterministic coverage state transitions;
- graceful cache-only operation when configured;
- verified backup and restore;
- explicit degraded/reauth-required states.

### 14.3 Compatibility

- Windows 11 and PowerShell 7 development environment;
- Python 3.12;
- MySQL 8;
- current OpenBB provider/router contracts;
- Workspace widget contracts;
- timezone-aware `Asia/Kolkata` semantics;
- use synchronous HTTP or a proven library path compatible with the project's
  Windows constraints.

### 14.4 Observability

Metrics shall include:

- authentication/connection state;
- instrument snapshot age and validation status;
- cache hit/miss counts;
- requested/fetched/persisted candle counts;
- coverage and unresolved gap counts;
- quote age and stale response count;
- API call count by class;
- throttled/retried/failed requests by sanitized category;
- database query and write latency;
- active streaming subscription count in Release 2.

Metrics and logs shall not carry credentials or account PII.

## 15. User journeys

### 15.1 First connection

1. Operator configures Kite app key/secret and exact redirect URL in private
   local settings.
2. OpenBB reports `login_required`.
3. Operator initiates `Connect Kite`.
4. Browser opens Kite's official login.
5. Kite redirects to the exact local callback with a request token.
6. Backend validates state and exchanges the token server-side.
7. Profile verification succeeds; token is stored securely.
8. Connection becomes `connected`.
9. Operator runs/observes the initial instrument synchronization.

### 15.2 Historical request

1. User requests `NSE:INFY`, daily interval, and a date range.
2. Provider resolves the active stable instrument identity and historical token
   version as needed.
3. Coverage service checks MySQL.
4. Complete cached ranges return immediately.
5. Missing eligible ranges are planned and fetched within limits.
6. Rows are validated and idempotently persisted.
7. Response returns data, coverage, source, and freshness metadata.

### 15.3 Expired session

1. Refresh receives a Kite `TokenException`.
2. Token is invalidated locally.
3. Background authenticated jobs stop safely.
4. Cached endpoints remain available according to cache-only policy and clearly
   report staleness.
5. Workspace shows `Reconnect Kite`.
6. Operator repeats the documented login flow.

### 15.4 Suspicious instrument import

1. Daily instrument file has missing columns or an abnormal record drop.
2. Import is marked failed/quarantined.
3. Existing active snapshot remains in service.
4. Health endpoint reports the old snapshot age and failed replacement.
5. Operator can inspect sanitized counts and retry.

## 16. API and widget surface

The exact routes are a design decision, but Release 1 must provide the
following capabilities:

### Standard OpenBB models

- equity search/instrument search;
- equity historical;
- equity quote/OHLC/LTP where standard contracts fit.

### Provider-specific operations

- connection/authentication status;
- instrument synchronization status;
- historical coverage;
- cache/sync health;
- provider market-session status.

### Workspace widgets

1. **Kite Connection & Sync Health**
2. **Indian Instrument Search**
3. **NSE/BSE Quote Watchlist**
4. **Indian Historical Chart**
5. **Market Session & Data Freshness**

Provider-specific status data must not be disguised as financial market data.

## 17. Acceptance criteria

### AC-01 Authentication

Given configured synthetic credentials and a simulated valid callback, the
backend exchanges the token server-side and exposes `connected` without
returning or logging secrets. A simulated `TokenException` produces
`reauth_required` and stops authenticated work.

### AC-02 Instrument master

A synthetic daily instrument CSV imports atomically, supports exact
exchange-qualified lookup, rejects ambiguous unqualified lookup, preserves
prior token versions, and refuses to activate an invalid replacement.

### AC-03 Historical cache

For a synthetic calendar with known gaps, the first query fetches only missing
ranges, persists validated candles, and returns complete coverage. Repeating
the query performs no upstream candle request and does not change business row
counts.

### AC-04 Partial coverage

An upstream omission or exhausted retry returns partial data with explicit
coverage and error metadata; it never returns a success-shaped empty or
complete response.

### AC-05 Quote scheduler

Concurrent widgets requesting overlapping instruments are coalesced/batched,
stay below the configured request rate, and receive timestamps and staleness.

### AC-06 Timezone/session

Historical and quote timestamps round-trip correctly between UTC storage and
`Asia/Kolkata` display across normal sessions, holidays, and incomplete current
candles.

### AC-07 OpenBB contracts

Provider registration, standard model mappings, credentials, command/API
surface, and generated reference metadata pass the relevant OpenBB tests.

### AC-08 Workspace

The five Release 1 widgets render against local cached/synthetic data, show
source and freshness, survive reload, and provide actionable authentication
and stale-data states.

### AC-09 Privacy and security

Synthetic test fixtures demonstrate that tokens, callback parameters, account
identifiers, holdings, balances, and order details do not appear in logs,
market-data responses, screenshots, or public tracking artifacts. Local code,
security, and privacy reviews pass.

### AC-10 Operations

Fresh setup, migration, instrument sync, bounded backfill, reconciliation,
backup, restore, cache-only mode, reauthentication, and rollback are documented
and successfully exercised in a disposable environment.

### AC-11 Licensing gate

Before connecting real data, the operator records a go/no-go decision on
private-use scope, subscription/entitlement, retention, and display behavior
against then-current Kite terms.

### AC-12 No trading

Release 1 contains no endpoint, widget, background job, or hidden feature that
can place, modify, or cancel an order.

## 18. Success metrics

### Product metrics

- at least 99% successful exact resolution for active NSE/BSE cash symbols in
  the imported master;
- at least 95% cache-hit ratio for repeated completed historical queries after
  initial backfill;
- zero unexplained silent-empty responses in acceptance testing;
- all initial Workspace widgets display freshness/provenance;
- operator can recover from daily expiry through a documented browser flow.

### Data-quality metrics

- zero duplicate candle natural keys;
- zero activated invalid instrument snapshots;
- zero persisted candles violating OHLC invariants;
- all unresolved gaps categorized;
- all stored timestamps timezone-aware by contract.

### Safety metrics

- zero secrets in source, logs, issue artifacts, fixtures, or frontend bundles;
- zero account-private fields in public market-data endpoints;
- zero trading mutation routes;
- zero public redistribution enabled by default.

## 19. Dependencies

### Required

- active Zerodha account with TOTP enabled;
- Kite developer app, API key/secret, and exact redirect URL;
- Connect subscription/entitlement for historical and realtime functionality
  used by the selected release;
- MySQL 8;
- OpenBB provider/core development environment;
- local Workspace deployment for widget acceptance;
- current official Kite documentation and terms review.

### Optional/later

- official Python Kite Connect SDK after dependency/security review;
- shared provider-neutral MySQL utilities extracted from `fmp_cached`;
- exchange calendar dependency if its NSE/BSE coverage is verified;
- WebSocket collector runtime for Release 2.

## 20. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Daily access-token expiry or invalidation | Refresh jobs stop unexpectedly | First-class connection state, visible reconnect, stop jobs on `TokenException`, cache-only mode |
| Instrument-token reuse | Historical data attributed to wrong contract | Stable internal ID, exchange/symbol natural key, dated token versions |
| Expired derivative instruments disappear from current master | Backfills become impossible | Daily snapshot retention before derivatives phase; document irrecoverable pre-integration history |
| Rate-limit breaches | 429 responses and unreliable widgets | Central scheduler, batching, conservative ceilings, retries with jitter |
| Empty upstream response interpreted as no trading | False completeness | Coverage state machine and calendar-aware reconciliation |
| Incorrect adjusted-price assumptions | Invalid returns/backtests | Label source semantics; do not synthesize adjusted data |
| Terms or entitlements change | Compliance or product breakage | Implementation/release legal checkpoint and configurable feature flags |
| Live data redistributed accidentally | Contractual breach | Loopback/private default, no public exposure, access controls, deployment docs |
| Secret leakage | Account compromise | Backend-only exchange, restricted store, log allowlist, security/privacy gates |
| FMP cache coupling | Fragile initialization and naming | Independent package/schema/config; extract only neutral utilities |
| Streaming fan-out from widgets | Excess connections/subscriptions | One managed collector and subscription registry |
| Private account data enters logs/issues | Privacy breach | Separate routes/tables, redaction tests, synthetic fixtures, local-only review |
| Misleading fundamentals expectations | Product confusion | Explicit source coverage and continued FMP/other-source use |

## 21. Decisions required before implementation

1. **Database boundary:** dedicated `openbb_kite_cache` database or
   `kite_*` tables in the current test/portfolio database?
   Recommendation: dedicated database with shared MySQL server.
2. **HTTP client:** official `pykiteconnect` SDK or reviewed minimal client?
   Recommendation: evaluate the official SDK first, pin and test it, but keep
   provider contracts independent of the SDK.
3. **Token store:** restricted local file/OS secret store or encrypted DB?
   Recommendation: restricted local secret file for the single-operator first
   release.
4. **Initial intervals:** daily only first, or daily plus selected intraday?
   Recommendation: daily plus 5/15/60-minute after range-limit tests.
5. **Quote retention:** latest row only or short time series?
   Recommendation: latest plus bounded 7-day snapshots, subject to terms
   review.
6. **Market calendar:** verified library, imported exchange calendar, or hybrid?
   Recommendation: verified calendar plus observed-session reconciliation.
7. **Cash exchanges:** NSE only first or NSE+BSE?
   Recommendation: both, while requiring exchange-qualified symbols.
8. **Release 2 live-tick persistence:** none, short retention, or aggregated
   candles? Recommendation: no raw tick retention until separately approved.
9. **Private account phase:** whether holdings/positions are needed after
   market-data release. No default assumption.
10. **Deployment geography and access:** confirm use within India and private
    access constraints before real-data activation.

## 22. References

- [Kite Connect product and pricing](https://zerodha.com/products/api/)
- [Kite Connect v3 introduction](https://kite.trade/docs/connect/v3/)
- [Login flow and session behavior](https://kite.trade/docs/connect/v3/user/)
- [Market quotes and instrument master](https://kite.trade/docs/connect/v3/market-quotes/)
- [Historical candle API](https://kite.trade/docs/connect/v3/historical/)
- [WebSocket streaming](https://kite.trade/docs/connect/v3/websocket/)
- [Exceptions and rate limits](https://kite.trade/docs/connect/v3/exceptions/)
- [Kite terms](https://kite.trade/terms/)
- [`fmp_cached` provider](../../openbb_platform/providers/fmp_cached/)

## 23. Approval record

Approval of this PRD authorizes detailed technical design and implementation
planning only when explicitly stated. It does not authorize:

- purchasing a subscription;
- storing real credentials;
- connecting a real Zerodha account;
- collecting market/account data;
- starting a live stream;
- exposing a service beyond loopback;
- implementing or enabling trading;
- committing, pushing, or opening a pull request.


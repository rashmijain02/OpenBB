# Kite Cached Indian-Markets Provider: Project Plan

**Status:** Draft implementation roadmap  
**Tracking:** [#1263 (Kite cached Indian-market provider: PRD and delivery roadmap)](https://github.com/rashmijain02/OpenBB/issues/1263)  
**Source requirements:** [Kite Cached Indian-Markets PRD](../Specs/Kite-Cached-Indian-Markets-PRD.md)  
**Plan boundary:** Planning only; no real credentials, subscription purchase,
account connection, data collection, trading, deployment, commit, push, or PR
is authorized by this document.

## 1. Delivery strategy

Build the integration as a sequence of independently verifiable vertical
slices. The critical path is:

```text
terms/entitlement decision
  -> provider-neutral design decisions
  -> authentication state machine
  -> instrument master and stable identity
  -> historical persistence and coverage
  -> quotes and shared throttling
  -> OpenBB provider registration
  -> Workspace widgets
  -> operational acceptance
```

Streaming, derivatives, and private brokerage views remain outside the core
critical path and require separate approval gates.

## 2. Workstreams

| Workstream | Scope | Primary output |
|---|---|---|
| Governance | Entitlement, terms, privacy, release scope | Recorded go/no-go decisions |
| Architecture | Provider/package, database, credentials, contracts | Technical design set |
| Authentication | Login redirect, callback, token exchange and state | Safe daily session workflow |
| Instruments | Daily master import and versioned identity | Searchable canonical universe |
| Historical | Candle acquisition, cache, coverage and quality | Durable OHLCV/OI provider |
| Quotes | Batched snapshots, TTL, scheduler | Fresh/stale quote service |
| OpenBB integration | Models, fetchers, registration, credentials | `kite_cached` provider |
| Workspace | Read-only widgets and application | Indian-market user experience |
| Operations | Sync/backfill/reconciliation/backup/runbooks | Repeatable local operation |
| Quality | Tests, security, privacy, performance and acceptance | Release evidence |

## 3. Phase plan

### Phase 0 — Approval, entitlement, and scope lock

**Purpose:** Prevent implementation on invalid commercial, regulatory, or
product assumptions.

**Tasks**

1. Review the current PRD with the operator.
2. Confirm active Zerodha account and TOTP capability without collecting
   credentials.
3. Confirm intended private-use deployment, geography, and audience.
4. Verify current Kite pricing, historical/realtime entitlements, terms,
   retention constraints, and redistribution restrictions.
5. Decide the Release 1 exchange/segment boundary.
6. Confirm no trading mutation and no public data display.
7. Record decisions for PRD §21.
8. Create implementation epic and child GitHub issues only after approval.

**Deliverables**

- approved/revised PRD;
- entitlement and licensing decision record;
- implementation epic with dependency-linked children;
- release scope and feature flags.

**Exit criteria**

- all ten PRD decisions are answered or explicitly deferred;
- private-use and data-retention posture is recorded;
- Release 1 is approved;
- no unresolved blocker changes the product boundary.

**Estimate:** 2–4 working days, including operator/legal/terms review.

### Phase 1 — Technical architecture and threat model

**Purpose:** Define how the requirements will be implemented before touching
provider code.

**Tasks**

1. Write `docs/designs/Kite-Cached-Indian-Markets-Design.md`.
2. Create component designs in dependency order:
   - `01-provider-and-package.md`;
   - `02-authentication-and-secrets.md`;
   - `03-instrument-identity.md`;
   - `04-database-schema.md`;
   - `05-historical-coverage.md`;
   - `06-quote-scheduler.md`;
   - `07-openbb-contracts.md`;
   - `08-workspace-widgets.md`;
   - `09-operations-and-observability.md`.
3. Evaluate the official Python SDK versus a minimal HTTP client.
4. Decide whether to extract provider-neutral MySQL helpers or implement an
   independent narrow database layer.
5. Define credential names and restricted token storage.
6. Define API error taxonomy and cache-only behavior.
7. Threat-model login CSRF, callback replay, token leakage, SQL injection,
   cross-account access, and public-data exposure.
8. Define performance benchmarks and test fixtures.

**Deliverables**

- approved technical design set;
- schema diagrams and migration strategy;
- threat model;
- API/model/widget contract inventory;
- dependency decision record.

**Exit criteria**

- each PRD acceptance criterion maps to a design component and planned test;
- no secret reaches the frontend by design;
- instrument-token reuse is handled structurally;
- database isolation and rollback are defined;
- local security/privacy reviewers find no blocking design flaw.

**Estimate:** 5–8 working days.

### Phase 2 — Provider scaffold and deterministic test harness

**Purpose:** Establish a safe package skeleton and synthetic provider simulator.

**Tasks**

1. Create `openbb_platform/providers/kite_cached`.
2. Add package metadata, provider registration, credential schema, and minimal
   health/status model.
3. Build a deterministic fake Kite HTTP service or response adapter covering:
   success, 400, 403 `TokenException`, 429, 500/503, timeouts, missing quote
   keys, malformed CSV, and partial candles.
4. Create synthetic instrument and candle fixtures with no real account data.
5. Add a fake clock and deterministic India market calendar fixture.
6. Add migration test infrastructure using a disposable database/schema.
7. Add secret/log redaction tests before any real integration call.

**Deliverables**

- importable provider package;
- deterministic synthetic API harness;
- initial migrations;
- unit/integration test scaffolding.

**Exit criteria**

- package registration and health/status tests pass;
- synthetic fixtures contain no PII;
- errors are typed and sanitized;
- migrations apply and roll back in the disposable environment.

**Estimate:** 4–6 working days.

### Phase 3 — Authentication and connection lifecycle

**Purpose:** Implement the daily user-controlled session workflow.

**Tasks**

1. Implement login initiation with random single-use state.
2. Implement exact local callback validation.
3. Implement server-side request-token checksum exchange.
4. Implement restricted token storage.
5. Verify the account through `/user/profile`.
6. Implement connection state transitions.
7. Handle natural expiry, master logout, concurrent invalidation, and
   `TokenException`.
8. Stop authenticated jobs when reauthentication is required.
9. Add sanitized status endpoint and operator reconnect command/UI.
10. Test callback replay, invalid state, expired request token, and log
    redaction.

**Deliverables**

- browser-assisted login workflow;
- connection state service;
- token lifecycle and logout;
- authentication runbook.

**Exit criteria**

- AUTH-001 through AUTH-009 pass with the simulator;
- no token appears in frontend source, logs, test reports, or errors;
- invalidated sessions stop upstream work and preserve cache-only access;
- local security/privacy review passes.

**Estimate:** 5–7 working days.

### Phase 4 — Instrument master and stable identity

**Purpose:** Establish the canonical universe required by every market-data
feature.

**Tasks**

1. Implement instrument snapshot schema and migrations.
2. Implement authenticated gzipped CSV download.
3. Normalize and validate columns/types.
4. Create stable internal instrument identity.
5. Persist dated token/contract versions.
6. Mark absent instruments inactive rather than deleting them.
7. Add active snapshot pointer/activation transaction.
8. Add exact and fuzzy search with ambiguity handling.
9. Filter Release 1 to approved NSE/BSE cash instruments.
10. Add snapshot quarantine and abnormal-count safeguards.
11. Add synchronization status and metrics.

**Deliverables**

- atomic daily instrument sync;
- versioned instrument database;
- OpenBB instrument search fetcher;
- sync-health endpoint and runbook.

**Exit criteria**

- INST-001 through INST-009 pass;
- token reuse and changed metadata tests preserve history;
- invalid snapshots cannot replace the last known-good snapshot;
- repeated import is idempotent.

**Estimate:** 6–9 working days.

### Phase 5 — Historical candles and coverage engine

**Purpose:** Deliver the primary durable market-data capability.

**Tasks**

1. Implement candle and coverage schemas.
2. Implement interval normalization.
3. Implement range-window planner using verified Kite limits.
4. Implement India session/calendar eligibility.
5. Implement cache read and missing-range detection.
6. Implement centrally throttled historical fetch.
7. Validate and normalize candles to UTC storage.
8. Implement idempotent upserts.
9. Implement coverage state transitions and reconciliation.
10. Handle OI and continuous futures fields without enabling derivatives UI.
11. Implement partial response metadata.
12. Map to the OpenBB equity historical standard model.
13. Add resumable CLI/service backfill.

**Deliverables**

- `kite_cached` historical fetcher;
- coverage engine;
- backfill and reconcile operations;
- historical data-quality dashboard/metrics.

**Exit criteria**

- HIST-001 through HIST-012 pass;
- AC-03, AC-04, and AC-06 pass;
- repeated complete query makes no upstream request;
- no invalid OHLC row persists;
- a database or upstream failure cannot appear as complete empty data.

**Estimate:** 10–15 working days.

### Phase 6 — Quote snapshots and shared scheduler

**Purpose:** Add current market snapshots without widget-driven rate-limit
failures.

**Tasks**

1. Implement quote snapshot schema and retention.
2. Implement exchange-qualified request resolution.
3. Implement batching up to the verified provider maximum.
4. Implement one shared quote scheduler and request coalescing.
5. Enforce conservative shared rate limits.
6. Add market-aware TTL and stale states.
7. Verify missing response keys individually.
8. Map quote, OHLC, and LTP contracts to OpenBB models.
9. Add cache-only and closed-market behavior.
10. Add concurrency, batching, and 429 tests.

**Deliverables**

- quote/OHLC/LTP fetchers;
- shared scheduler;
- retention operation;
- freshness metrics.

**Exit criteria**

- QUOTE-001 through QUOTE-007 pass;
- AC-05 passes under concurrent simulated widgets;
- no endpoint exceeds configured rate budgets;
- all outputs carry age and provenance.

**Estimate:** 6–9 working days.

### Phase 7 — OpenBB command/API integration

**Purpose:** Make the data consistently available through the supported
platform.

**Tasks**

1. Finalize provider model registry.
2. Add provider credentials and settings reference metadata.
3. Register standard and provider-specific routes.
4. Generate/update package/reference artifacts through existing tooling.
5. Add API validation for exchange-qualified symbols and intervals.
6. Add error mapping and response metadata.
7. Add smoke tests through Python API and local REST API.
8. Document supported/unsupported source capabilities.

**Deliverables**

- supported OpenBB provider commands/routes;
- generated reference metadata;
- API usage documentation.

**Exit criteria**

- OBB-001 through OBB-008 pass;
- provider loads in a fresh supported environment;
- standard model tests and route smoke tests pass;
- no FMP provider behavior regresses.

**Estimate:** 5–7 working days.

### Phase 8 — Workspace Indian Markets application

**Purpose:** Deliver the user-facing read-only experience.

**Tasks**

1. Define widget contracts and empty/error/loading states.
2. Implement connection/sync-health widget.
3. Implement instrument search widget.
4. Implement quote watchlist with freshness.
5. Implement historical chart with interval and range controls.
6. Implement market-session/data-freshness widget.
7. Add an Indian Markets application template.
8. Ensure no order controls or private brokerage fields are present.
9. Test reauthentication, rate-limit, stale-cache, inactive-symbol, and
   partial-history states.
10. Validate reload persistence and browser behavior in local Workspace.

**Deliverables**

- five Release 1 widgets;
- application template;
- operator usage documentation.

**Exit criteria**

- UI-001 through UI-007 pass;
- AC-08 passes in a real browser;
- provenance and freshness are visible;
- local code/security/privacy reviews pass.

**Estimate:** 7–10 working days.

### Phase 9 — Operational hardening and Release 1 acceptance

**Purpose:** Prove repeatable setup, recovery, quality, and safety.

**Tasks**

1. Finalize migration/setup/start/stop/status/reconnect procedures.
2. Exercise clean setup in a disposable environment.
3. Exercise instrument sync and bounded historical backfill.
4. Exercise failure/restart/resume.
5. Exercise backup and restore.
6. Exercise cache-only mode through a provider outage.
7. Exercise token expiry and reauthentication.
8. Run performance benchmarks.
9. Run provider tests, OpenBB checks, Workspace browser acceptance, and
   regression tests.
10. Run local code, security, and privacy review skills.
11. Resolve all high-confidence findings.
12. Produce an implementation report and known-limitations list.

**Deliverables**

- operational runbook;
- test and benchmark evidence;
- review reports;
- Release 1 implementation report;
- go/no-go decision.

**Exit criteria**

- AC-01 through AC-12 pass;
- no unresolved critical/high security or privacy finding;
- backup/restore and rollback are proven;
- operator explicitly approves real-account activation.

**Estimate:** 5–8 working days.

## 4. Optional post-Release-1 phases

### Phase 10 — Streaming

**Prerequisites:** Release 1 stable, explicit approval, WebSocket design and
retention decision.

**Scope**

- one managed WebSocket collector;
- subscription registry;
- up to provider-supported connection/subscription ceilings;
- reconnect with bounded backoff;
- heartbeat and stale-stream detection;
- latest-tick distribution to Workspace;
- no raw-tick persistence by default.

**Estimate:** 8–12 working days.

### Phase 11 — Derivatives

**Prerequisites:** daily instrument snapshots have accumulated, derivative
identity design approved.

**Scope**

- NFO/BFO/MCX instruments as approved;
- expiry/strike/type/lot metadata;
- futures continuous daily history;
- OI analytics;
- no claim of reconstructing unavailable expired options history.

**Estimate:** 10–15 working days.

### Phase 12 — Private brokerage views

**Prerequisites:** privacy design, authenticated local route, retention and
deletion decisions.

**Scope**

- holdings;
- positions;
- margins/funds;
- trades and order history;
- snapshots and read-only analytics;
- no mutations.

**Estimate:** 8–12 working days.

## 5. Dependency graph

| Work item | Depends on |
|---|---|
| Phase 1 architecture | Phase 0 scope/entitlement |
| Phase 2 scaffold | Phase 1 provider/schema/test decisions |
| Phase 3 authentication | Phase 2 scaffold and threat model |
| Phase 4 instruments | Phase 2 database scaffold; Phase 3 authenticated client |
| Phase 5 historical | Phase 4 stable identities |
| Phase 6 quotes | Phase 4 stable identities; Phase 3 auth; shared limiter design |
| Phase 7 OpenBB integration | Phases 4–6 working contracts |
| Phase 8 Workspace | Phase 7 API contracts |
| Phase 9 acceptance | Phases 3–8 |
| Phase 10 streaming | Release 1; separate approval |
| Phase 11 derivatives | Instrument snapshot history; separate approval |
| Phase 12 account views | Auth; privacy/access design; separate approval |

## 6. Proposed implementation issue breakdown

Create these only after Phase 0 approval. Titles include no sensitive account
information.

| Order | Proposed issue |
|---:|---|
| 1 | `[kite] Decide entitlement, retention, database, and Release 1 scope` |
| 2 | `[kite] Design provider architecture and threat model` |
| 3 | `[kite] Scaffold kite_cached provider and deterministic fake API` |
| 4 | `[kite] Implement secure login callback and connection lifecycle` |
| 5 | `[kite] Add versioned instrument-master persistence and synchronization` |
| 6 | `[kite] Add exchange-qualified instrument search` |
| 7 | `[kite] Implement historical candle schema and range planner` |
| 8 | `[kite] Implement historical acquisition, validation, and idempotent cache` |
| 9 | `[kite] Add coverage reconciliation and resumable backfill` |
| 10 | `[kite] Implement quote batching, TTL, and shared scheduler` |
| 11 | `[kite] Register OpenBB standard and provider-specific models` |
| 12 | `[kite] Add connection, search, watchlist, history, and freshness widgets` |
| 13 | `[kite] Add operations, backup, restore, and cache-only runbooks` |
| 14 | `[kite] Complete Release 1 performance and browser acceptance` |
| 15 | `[kite] Complete local code, security, and privacy review gates` |

## 7. Testing strategy

### 7.1 Unit tests

- instrument CSV parsing and validation;
- stable identity and token-version lifecycle;
- query normalization;
- timezones and interval alignment;
- range splitting and gap classification;
- OHLCV/OI validation;
- connection state transitions;
- exception mapping;
- rate limiter and retry policy;
- cache freshness;
- secret/log redaction.

### 7.2 Property and boundary tests

- arbitrary valid candle sequences preserve invariants;
- repeated upserts remain idempotent;
- range planner produces non-overlapping bounded windows;
- UTC/IST transformations round-trip;
- ambiguous symbols never select silently;
- rate limiter never exceeds configured ceilings under concurrency.

### 7.3 Integration tests

- disposable MySQL migration and rollback;
- instrument snapshot activation/quarantine;
- first historical miss followed by cache hit;
- partial upstream response and reconciliation;
- quote batching with missing instruments;
- session expiry during a backfill;
- database read/write failures;
- process restart and job resume.

### 7.4 Contract tests

- official/synthetic Kite response shapes;
- OpenBB standard model outputs;
- provider registration and generated metadata;
- Workspace widget data contracts.

### 7.5 Browser acceptance

- connection state and reconnect prompt;
- instrument search;
- watchlist freshness;
- historical chart;
- stale/cache-only state;
- rate-limit and partial-data errors;
- reload persistence;
- absence of order controls.

### 7.6 Safety reviews

Before real account activation:

1. local code review;
2. local security review;
3. local privacy review;
4. secret/PII scan of changes and test artifacts;
5. explicit operator review of terms and deployment exposure.

## 8. Rollout plan

### Stage A — Synthetic only

- fake Kite service;
- disposable database;
- no credentials;
- all provider and Workspace behavior exercised with synthetic data.

### Stage B — Instrument metadata only

- real login;
- one instrument-master import;
- no historical, quotes, streaming, or account data;
- validate secrets, terms, and snapshot behavior.

### Stage C — Small historical canary

- approved cash symbols only;
- daily interval;
- bounded recent range;
- reconciliation and cache-hit verification.

### Stage D — Broader historical

- approved NSE/BSE cash universe or operator watchlist;
- selected intraday intervals;
- resumable bounded backfill;
- performance and storage review.

### Stage E — Quotes and Workspace

- bounded watchlist;
- central scheduler;
- private loopback Workspace;
- freshness and stale-state acceptance.

### Stage F — Release 1

- operational runbook;
- review gates complete;
- backup/restore complete;
- explicit operator go-live approval.

## 9. Rollback plan

1. Disable the `kite_cached` provider and background synchronization feature
   flags.
2. Revoke/delete the local access token through supported logout.
3. Stop Kite-specific workers without stopping unrelated OpenBB/FMP services.
4. Preserve MySQL data for diagnosis unless explicit deletion is approved.
5. Restore the last known-good schema backup if a migration caused the issue.
6. Revert provider registration/reference metadata through the normal branch
   workflow.
7. Verify FMP and other existing providers remain healthy.
8. Record sanitized failure category and rollback evidence.

No rollback step may drop a broad database, delete unrelated tables, revoke the
operator's Zerodha account, or expose tokens in diagnostics.

## 10. Schedule and staffing estimate

### Release 1

| Phase | Estimate |
|---|---:|
| 0. Approval and scope | 2–4 days |
| 1. Architecture | 5–8 days |
| 2. Scaffold/test harness | 4–6 days |
| 3. Authentication | 5–7 days |
| 4. Instruments | 6–9 days |
| 5. Historical | 10–15 days |
| 6. Quotes | 6–9 days |
| 7. OpenBB integration | 5–7 days |
| 8. Workspace | 7–10 days |
| 9. Hardening/acceptance | 5–8 days |
| **Total sequential** | **55–83 working days** |

With one primary engineer and focused review support, plan approximately
12–17 calendar weeks. After architecture and scaffold completion, limited
parallelism is possible between authentication hardening, schema work,
documentation, and Workspace contract preparation, but the historical and
identity critical path should remain sequential.

### Review/support roles

- product/operator owner for decisions and acceptance;
- provider/backend engineer;
- Workspace frontend engineer;
- data-quality reviewer;
- security/privacy reviewer;
- terms/compliance reviewer as needed.

## 11. Milestones

| Milestone | Evidence |
|---|---|
| M0 Scope approved | PRD decisions recorded; implementation epic created |
| M1 Architecture approved | Design set, threat model, schema and contract mapping |
| M2 Safe connection | Synthetic login/expiry tests and review pass |
| M3 Canonical universe | Versioned instrument sync/search accepted |
| M4 Historical MVP | Daily cache miss/hit/idempotency and coverage accepted |
| M5 Market-data MVP | Selected intraday and quotes accepted |
| M6 OpenBB provider | Commands/routes/reference metadata pass |
| M7 Workspace MVP | Five widgets pass browser acceptance |
| M8 Release 1 | Operations, reviews, backup/restore and operator go-live |

## 12. Definition of done for Release 1

Release 1 is complete only when:

- all PRD Release 1 functional requirements are implemented or explicitly
  removed through approved PRD revision;
- AC-01 through AC-12 pass;
- supported setup and operation are documented and reproducible;
- fresh setup, restart, reauthentication, backfill resume, backup, restore,
  and cache-only operation are verified;
- no real secret or account data is present in source, fixtures, logs, issues,
  screenshots, or reports;
- local code, security, and privacy reviews pass;
- no order/trading capability exists;
- the operator explicitly approves activation;
- source publication follows the repository's issue, branch, review, commit,
  and fork-only PR rules.

## 13. Immediate next decision

Review and approve or revise:

1. dedicated `openbb_kite_cache` database;
2. NSE+BSE cash markets for Release 1;
3. daily plus 5/15/60-minute initial historical intervals;
4. restricted local-file token storage;
5. official SDK evaluation before choosing the client;
6. no raw live-tick retention;
7. no holdings/positions until after Release 1;
8. private loopback-only use within the permitted deployment scope.

After those decisions, the next authorized artifact is the technical design,
not immediate real-account integration.

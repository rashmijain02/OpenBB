# Feature Specification: M1 offline database and API contract (Fidelity via SnapTrade)

**Feature Branch**: `docs/fs-portfolio-db-design-gh-1549` (spec); implementation branches per FS issue

**Created**: 2026-12-17

**Status**: Draft (G2 input). Parent epic #1540, milestone "PDP M1: offline database and API contract (phase 1)".

**Input**: Lead dispatch for FS-009 (#1549) plus openbb-dev-cycle Phase 1 for milestone M1: "Spec the offline
source mirror (`openbb_snaptrade_cache`), the new canonical portfolio database (`openbb_portfolio`), their
privileges, and the DB-only local read API contract. Everything offline; no live SnapTrade or brokerage call."

Companion artifacts: [plan.md](plan.md), [data-model.md](data-model.md) (the FS-009 deliverable),
[privileges.md](privileges.md), [tasks.md](tasks.md).

The product source is the owner's local PRD (`openbb-fidelity-snaptrade-integration-prd-2026-12-16.md`, kept
outside the repo). Section numbers below ("PRD 13.3") refer to it. Nothing from it is copied wholesale.

## Scope

In scope for M1 (offline only):

- Schema and privilege design for the two new schemas, and dry-run-by-default DDL migrations for them.
- Pinned SDK/OpenAPI snapshot, synthetic fixtures and a network-deny/MySQL-isolation test harness.
- Worker-only read adapter (allowlist, cost guard, pagination completeness), exercised only against fixtures.
- Source-mirror repository, pure normalizers, account mapping engine, connector control plane.
- Source-lineage AI exclusion.
- DB-only canonical read API, restricted mirror read API, and the `snaptrade_cached` DB-only provider.
- Migration of legacy CSV-derived portfolio facts into `openbb_portfolio` as a *source* (legacy tables untouched).
- The G2 accounting and schema contract review.

Out of scope for M1: any live SnapTrade/Fidelity call (blocked until G0 + G1), publication automation beyond
manual-first (D4), order and lot activation (D6), webhooks (D9), the IBKR AC-26 work, and any write to
`openbb_fmp_cache_test`.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Reviewable schemas created by dry-run migrations (Priority: P1)

The owner reviews the printed DDL for `openbb_snaptrade_cache` and `openbb_portfolio`, then applies it to the
owner-PC MySQL instance with `--apply`. Re-running is a no-op. The FMP schema can never be the target.

**Why this priority**: Every other story persists into these schemas; G2 signs off on this DDL.

**Independent Test**: Run each migration module with no flags against a throwaway schema name and a fake
connection; assert the printed DDL and target, that nothing executes, and that `openbb_fmp_cache_test` is refused.

**Acceptance Scenarios**:

1. **Given** no flags, **When** a migration runs, **Then** it prints the target schema and DDL and executes nothing.
2. **Given** `--apply` and target `openbb_fmp_cache_test`, **When** the migration runs, **Then** it exits non-zero before connecting.
3. **Given** the schema already exists, **When** `--apply` runs again, **Then** no object changes (idempotent).

---

### User Story 2 - Provider-faithful source mirror, rebuilt offline (Priority: P1)

Synthetic SnapTrade responses (from the pinned snapshot's shapes) are stored as encrypted, content-addressed
payloads plus typed rows, with explicit completeness. Typed tables can be rebuilt from payloads alone.

**Why this priority**: The mirror is the durable evidence every later step depends on (PRD 13.3, 13.7).

**Independent Test**: Feed fixture pages through the repository with sockets blocked; drop typed rows; rebuild
from payloads; compare hashes.

**Acceptance Scenarios**:

1. **Given** a full page set, **When** the batch commits, **Then** payloads, typed rows and coverage commit atomically and the batch is `complete`.
2. **Given** a missing page, **When** the batch ends, **Then** it is `incomplete` and never `complete`.
3. **Given** a verified empty account, **When** the batch commits, **Then** a `complete_empty` parent row exists with zero children.
4. **Given** the same transaction id with changed content, **When** observed, **Then** a new observed revision is stored and the old one is kept.

---

### User Story 3 - Deterministic, exact-decimal normalization (Priority: P1)

Mirror rows become canonical candidates with Decimal-only values, distinct zero/null/absent/unsupported states,
instrument identity by provider id and identifiers (never ticker text), and signed activity effects.

**Why this priority**: G2 signs off on decimals, identity, dedupe and corrections.

**Independent Test**: Normalize fixtures twice; outputs and output hashes are identical; overflow and excess
scale are rejected, not rounded.

**Acceptance Scenarios**:

1. **Given** a value with more fractional digits than the column scale, **When** normalized, **Then** the record is rejected with a schema-capacity error.
2. **Given** buying power and cash, **When** normalized, **Then** they stay separate components; buying power is never cash.
3. **Given** an unknown activity type, **When** normalized, **Then** it is staged as unclassified, never buy/sell.

---

### User Story 4 - Apps read canonical facts through a DB-only API (Priority: P2)

Advisor, Portfolio Manager and Trading Intelligence read accounts, balances, positions and activities through
`/api/v1/portfolio` with a single envelope, decimal strings and an explicit `cache_state`. No read ever calls
SnapTrade.

**Why this priority**: This is the app-facing contract; it depends on US1-US3.

**Independent Test**: Network-denied contract suite over hit/stale/verified-empty/miss/unsupported/unavailable,
including a dropped DB connection.

**Acceptance Scenarios**:

1. **Given** MySQL is unreachable, **When** an app reads positions, **Then** it gets a retryable `unavailable` error, never empty success.
2. **Given** a known account never fetched, **When** read, **Then** `cache_state=miss` with null coverage, not "0 holdings".
3. **Given** an unknown or unauthorized account id, **When** read, **Then** the error does not reveal whether it exists.

---

### User Story 5 - Owner-controlled consent and account mapping (Priority: P2)

The owner records consent, maps discovered accounts to canonical accounts (new accounts default-excluded), and
enqueues syncs. Nothing can be enqueued without consent; mapping never merges on labels or last four digits.

**Why this priority**: Gates all retrieval; needed before G3 but buildable offline now.

**Independent Test**: Control-plane tests with owner session + CSRF; widget token alone rejected; policy epoch
increments on every pause/approval change.

**Acceptance Scenarios**:

1. **Given** no consent record, **When** a sync job is requested, **Then** it is refused and the blocked status is readable.
2. **Given** a reconnect with a new remote account id, **When** discovered, **Then** a continuity review is created, not a new account.

---

### User Story 6 - Private financial facts never reach AI (Priority: P1)

Every SnapTrade-derived (and legacy brokerage) fact carries a privacy classification that propagates to derived
aggregates. AI paths get only the D5 status allowlist.

**Why this priority**: D5 and PRD 15.3 are hard constraints that must hold before any data lands.

**Independent Test**: Canary values in fixtures never appear in captured model requests, direct or mixed-source.

**Acceptance Scenarios**:

1. **Given** a mixed-source aggregate, **When** the assistant requests it, **Then** retrieval is denied server-side.
2. **Given** a status request, **When** answered, **Then** only provider name, read-only mode, configured state, last success timestamps, generic error category and operational counts appear.

---

### User Story 7 - Legacy CSV facts enter the canonical DB as a source (Priority: P2)

Existing `Portfolio_Positions`, `account_activity`, `open_lots`, `realized_lots`, owner configuration and the
account register are imported into `openbb_portfolio` with lineage, by a reviewed dry-run migration that only
reads the legacy schema. Legacy tables are never rewritten.

**Why this priority**: Apps must see one set of facts; a second writable ledger is forbidden (PRD 9 item 9).

**Independent Test**: Import a synthetic legacy fixture into a throwaway schema twice; second run inserts
nothing; the legacy-side connection is asserted read-only (SELECT-only SQL text).

**Acceptance Scenarios**:

1. **Given** a legacy row already imported, **When** the import re-runs, **Then** no duplicate is created.
2. **Given** a legacy `open_lots` row, **When** imported, **Then** its fingerprint is kept as a lineage key, not re-derived from rounded floats.

---

### User Story 8 - G2 contract review (Priority: P1)

The lead and owner review decimals, identity, dedupe, corrections, complete-snapshot behaviour, roles and the
dry-run DDL against G1 observations, and approve the migrations for apply.

**Independent Test**: The G2 checklist in [plan.md](plan.md) is fully answered with evidence links.

### Edge Cases

- Disabled connection returned with HTTP 200: detected from the body, coverage becomes `error`, no data loss.
- Partial or malformed page: batch `incomplete`; previous accepted generation stays effective.
- Position and balance as-of times differ: stored separately; combined views labelled mixed-as-of.
- Core money-market sweep reported both as a position (`cash_equivalent=true`) and in cash: counted once by an explicit, G1-verified rule; until verified, `counted_in_cash=unresolved` blocks unattended net-worth publication.
- Unknown currency or unclassified balance component: blocks net-worth publication for that account.
- Lot without acquisition date: stored with a NULL date; never invented to satisfy a legacy NOT NULL.
- Id-less transactions with identical content on the same day: fingerprint plus occurrence index; ambiguity flagged.
- Out-of-order older snapshot: retained as evidence; never moves the effective generation backwards.
- Value with more precision than the column: rejected, never rounded.
- Remote id longer than its column: rejected with a schema-capacity error, never truncated.
- Tax lots unavailable because the add-on is billable (D8): capability `unsupported`; existing CSV lots untouched.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The system MUST keep provider source evidence in `openbb_snaptrade_cache` and accepted facts in `openbb_portfolio`, both durable in the owner-PC MySQL instance (PRD FR-051, FR-053).
- **FR-002**: No migration, repository or test MUST ever target `openbb_fmp_cache_test` (or `openbb_fmp_cache`) for writes or DDL; migration modules MUST refuse it before connecting.
- **FR-003**: Every migration MUST be dry-run by default, require `--apply`, and be idempotent.
- **FR-004**: Mirror evidence MUST be append-only: new observed revisions are added, prior ones never overwritten (PRD 13.3).
- **FR-005**: Snapshot completeness MUST be an explicit parent record, including zero-row complete snapshots (PRD 13.4, FR-058).
- **FR-006**: Money, units, prices and rates MUST be stored as fixed-point DECIMAL with the precision in [data-model.md](data-model.md); values that overflow or exceed the scale MUST be rejected, never rounded.
- **FR-007**: No identity or uniqueness key MUST include a float-derived or rounded value.
- **FR-008**: Zero, null, absent and unsupported MUST remain distinguishable for every nullable financial value.
- **FR-009**: Canonical tables MUST use opaque primary keys; provider ids MUST be namespaced aliases; every canonical table MUST carry `owner_id` (PRD 13.4, FS-011).
- **FR-010**: Canonical facts MUST support both economic-date (`valid_as_of`) and as-known-at (`observed_at`, generation publish/supersede times) queries, stable across later corrections (PRD FR-059).
- **FR-011**: Each MySQL principal MUST resolve its schema explicitly per connection and MUST NOT read FMP's global database configuration.
- **FR-012**: Distinct MySQL roles MUST separate sync writing, normalizing/publishing, owner control, canonical reading, mirror reading and raw-payload reading; FMP, AI and widget principals MUST hold no grant on either new schema ([privileges.md](privileges.md)).
- **FR-013**: Legacy tables MUST enter `openbb_portfolio` only through a reviewed, read-only-on-legacy migration; there MUST be exactly one writable copy of each fact class at any time.
- **FR-014**: Raw payloads MUST be encrypted at rest and MUST NOT include auth headers, signatures, portal tokens or signed URLs.
- **FR-015**: Application read APIs and the `snaptrade_cached` provider MUST NOT import the SnapTrade adapter or hold its credentials, and MUST NOT call upstream on miss, stale, outage or unknown resource (PRD FR-052).
- **FR-016**: The canonical API MUST use the PRD 13.6 envelope, decimal strings, and `cache_state` in {hit, stale, verified-empty, miss, unsupported, unavailable}.
- **FR-017**: Privacy classification MUST travel with canonical rows and derived aggregates; AI paths MUST receive only the D5 status allowlist.
- **FR-018**: Financial cache and history MUST NOT be removed by TTL or FMP prune jobs (PRD FR-060, 15.4).
- **FR-019**: Local mappings, notes, portfolio assignments and precedence decisions MUST live in owner-written tables separate from provider-owned fields and MUST survive refreshes (PRD FR-057).
- **FR-020**: All tests MUST run network-denied, with temp HOME and dead `DB_*`/`MYSQL_*`, against throwaway schemas or SQL-text assertions only.

### Key Entities

Full column-level design is in [data-model.md](data-model.md). In summary:

- **Source connection / account / instrument**: provider-faithful identities with observed revisions.
- **Snapshot batch**: immutable generation of one account resource with completion state.
- **Source payload**: encrypted, content-addressed response evidence with observation lineage.
- **Coverage, sync run, capability**: completeness, job state and support evidence.
- **Owner, household, membership, application grant, consent policy, policy epoch**: local authority.
- **Account, account source link, classification**: stable economic account and its source aliases.
- **Portfolio, assignment, grouping**: app-managed views over shared accounts.
- **Account snapshot, balance, position, activity (+ revisions, source links), transfer link, order, lot**: accepted facts.
- **Receipt, canonical generation, source lineage, privacy classification, precedence, reconciliation decision, approval policy**: publication and decisions.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 100% of PRD 13.3 and 13.4 logical tables and 100% of the named legacy tables have a recorded disposition in [data-model.md](data-model.md).
- **SC-002**: Every migration test passes with zero network sockets opened and zero connections to a non-throwaway schema.
- **SC-003**: Rebuilding typed mirror tables from payloads reproduces identical content hashes for 100% of fixture batches.
- **SC-004**: Normalizing the same fixture twice yields byte-identical candidate hashes.
- **SC-005**: Zero canary values appear in logs, exceptions or captured model requests across the M1 suites.
- **SC-006**: The canonical API contract suite covers all six `cache_state` values with zero upstream calls.
- **SC-007**: `SHOW GRANTS` for the FMP, AI and widget principals lists no privilege on either new schema (owner-run check at G2/G3).
- **SC-008**: Re-running the legacy import inserts zero rows; legacy table checksums are unchanged before and after.

## Assumptions

Recorded instead of asking (lead to confirm at G2):

- A1: Target is the owner-PC MySQL 8.0+ instance (roles, column-level grants, CHECK constraints, functional indexes available). The masterslab Docker MySQL is a test target only.
- A2: Fidelity-only scope (D2); crypto and non-ISO currency codes are out of scope, so 3-letter ISO 4217 codes suffice and `XXX` means "not reported".
- A3: SnapTrade decimals arrive as decimal strings (`format: decimal`) on `positions/all`, `balances/v2`, transactions and tax lots in the pinned snapshot being vendored by FS-006; legacy `holdings`/`positions` JSON numbers are parsed with Decimal (never float) and only used if `positions/all` is unavailable.
- A4: Tax lots and recent orders are billable add-ons or paid calls under D8; their tables exist but stay empty with capability `unsupported` until D6 and the owner approve.
- A5: Payload encryption is application-level AES-256-GCM with a key held only by the sync writer; MySQL TDE is optional defence in depth.
- A6: Cutover of CSV publishing from legacy tables to `openbb_portfolio` is a later milestone (publisher FS-027..029) behind a disabled-by-default flag; M1 only imports legacy facts as a source.
- A7: The FS GitHub issues already exist, so constitution principle II (stories as sub-issues) is satisfied by mapping stories to existing FS issues in [tasks.md](tasks.md).

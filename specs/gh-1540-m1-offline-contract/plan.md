# Implementation Plan: M1 offline database and API contract

**Branch**: `docs/fs-portfolio-db-design-gh-1549` (this plan) | **Date**: 2026-12-17 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/gh-1540-m1-offline-contract/spec.md`; program brief (lead, local) and the
owner's local PRD sections 8, 9, 11, 13.1-13.7, 15.3-15.5.

## Summary

Build, entirely offline, the durable local data platform for Fidelity data read through SnapTrade: a private,
append-only source mirror (`openbb_snaptrade_cache`), a new canonical portfolio database (`openbb_portfolio`), the
roles that separate their writers and readers, and DB-only read APIs. Legacy CSV-derived portfolio facts in
`openbb_fmp_cache_test` enter `openbb_portfolio` as a read-only source. No live SnapTrade call until G0 + G1.

## Technical Context

**Language/Version**: Python 3.10+ (CI lint on 3.10), `.venv_portfolio`.

**Primary Dependencies**: PyMySQL (existing), FastAPI (existing import-wizard app), pinned SnapTrade SDK/OpenAPI
snapshot (FS-006, test fixtures only), `cryptography` AES-GCM for payload encryption (confirm already in the venv
during FS-013; if not, it is a new pinned dependency for owner approval).

**Storage**: MySQL 8.0+ on the owner PC: two new schemas. InnoDB, utf8mb4, strict SQL mode.

**Testing**: pytest via `run-cluster.ps1` clusters (`fs` inner loop, `component` gate), sockets blocked, temp HOME,
dead `DB_*`/`MYSQL_*`, throwaway schemas or SQL-text assertions only.

**Target Platform**: Windows owner PC (service host) plus masterslab Docker for UI tests.

**Project Type**: Library packages inside `portfolio_utils` + one OpenBB provider package.

**Performance Goals**: Single household; sync is rate-limited by SnapTrade (250 req/min customer, 10 req/min per
account per the snapshot). No throughput target in M1.

**Constraints**: $0 spend (D8), read-only brokerage operations, AI sees only the D5 status allowlist, no TTL
deletion of financial history, no upstream call from any read path.

**Scale/Scope**: Fidelity accounts of one household (D2), years of history; payload storage bounded by the
storage-threshold pause (FS-013).

## Constitution Check

| Principle | Status |
|---|---|
| I Fork independence | Pass: all work in `rashmijain02/OpenBB`; no upstream target. |
| II Issue first | Pass: every task maps to an existing FS issue under epic #1540 ([tasks.md](tasks.md)). |
| III Test first | Pass by plan: every code task starts red; real-path check = owner-run dry-run of each migration printing DDL against the owner-PC target (no apply by agents). |
| IV Data providers | Pass: instrument enrichment uses locally cached `fmp_cached` data only; no new market-data provider. |
| V Private data stays private | Pass: synthetic fixtures only; payloads encrypted; masking via `openbb_platform/tools/portfolio_utils/portfolio_utils/import_wizard/masking.py`; D5 AI exclusion. |
| VI Integration flow | Pass: side branches from `portfolio`, PRs by the lead. |

Re-checked after design: no violations; no Complexity Tracking entries.

## Project Structure

### Documentation (this feature)

```text
specs/gh-1540-m1-offline-contract/
├── spec.md          # feature spec
├── plan.md          # this file
├── data-model.md    # FS-009 deliverable: tables, types, keys, legacy dispositions
├── privileges.md    # FS-009 deliverable: roles, grants, schema resolution
└── tasks.md         # tasks mapped to FS issues
```

API contracts (`contracts/`) are produced by FS-019 and FS-020 themselves; this plan fixes their envelope and
`cache_state` semantics (spec FR-016).

### Source Code (repository root)

All new packages are **planned** (none exist yet). Lead decision on layout, under
`openbb_platform/tools/portfolio_utils/portfolio_utils/`:

```text
portfolio_utils/
├── snaptrade/              # planned: worker-only adapter (FS-007/008), probe CLI (FS-004), sync (FS-024)
│   └── normalize/          # planned: pure normalizers (FS-014/015)
├── snaptrade_cache/        # planned: mirror DDL migration (FS-010), repository (FS-013)
├── portfolio_db/           # planned: canonical DDL (FS-011/012a/012b), mapping (FS-016), read API (FS-019),
│                           #          publishers/reconciliation later (FS-027..029)
└── import_wizard/          # existing: control plane additions (FS-017), masking.py reused
tests/
├── snaptrade/              # planned (FS-006 adds fixtures/ with the pinned OpenAPI snapshot)
└── portfolio_db/           # planned
```

Planned provider package: `openbb_platform/providers/snaptrade_cached/` (FS-021, DB-only). Design docs (if any
are promoted from this spec): `openbb_platform/tools/portfolio_utils/docs/portfolio-data-platform/` (planned).

**Structure Decision**: The `snaptrade/` adapter is never imported by `portfolio_db/`, `snaptrade_cache/` readers or
the provider (AST import-boundary tests in FS-007 and FS-019/021). It is not an OpenBB provider.

## Design decisions (research summary)

| # | Decision | Rationale | Alternatives rejected |
|---|---|---|---|
| R1 | New schema `openbb_portfolio` for canonical facts (owner decision 2026-12-17) | Clean privilege boundary; FMP schema stays public-market only | Extending legacy tables in `openbb_fmp_cache_test` (would require DDL in the live FMP DB) |
| R2 | Fixed-point types MONEY (24,8), UNITS (30,12), PRICE (24,10), RATE (24,12); reject on overflow/excess scale | Snapshot fields are unbounded decimal strings; rounding is forbidden | Reusing legacy (14,4)/(16,2) (truncation risk); storing strings only (no SQL arithmetic) |
| R3 | Paired `VSTATE` columns for nullable financial values | Zero/null/absent/unsupported must differ (brief) | Sentinel values (ambiguous); JSON-only (not queryable) |
| R4 | `CHAR(36)` UUIDv4 opaque ids for exposed rows, BIGINT for internal children | Opaque, no count leakage, simple in PyMySQL | ULID/UUIDv7 (not in 3.10 stdlib); BINARY(16) (harder to debug, small gain) |
| R5 | Append-only observed revisions + column-level UPDATE grants + freeze triggers | Evidence must never be overwritten; enforce in the DB, not only code | Code-only discipline |
| R6 | Payload content address = HMAC-SHA-256 with local key; AES-256-GCM ciphertext | Plain hashes of small financial JSON can be confirmed by guessing | Plain SHA-256; MySQL TDE alone (DB users could still read plaintext) |
| R7 | `active_marker` (1/NULL) trick for "one active row" | MySQL lacks partial unique indexes | Triggers only |
| R8 | Legacy facts: migrate-in as source now; legacy stays the single writable copy until a gated cutover | One writable copy at all times; no second ledger (PRD 9 items 6, 9) | Dual-write (two writable copies); views over legacy for everything (cannot add lineage, states or revisions) |
| R9 | Compat views live in `openbb_portfolio`, `SQL SECURITY DEFINER` with a locked definer | Readers need no legacy grant; no DDL in the FMP schema | Views inside the FMP schema |
| R10 | Explicit per-component DB settings, `SELECT DATABASE()` check, no `openbb_fmp_cached` import | FMP global config can silently redirect (see `db_target.py`) | Reusing `DatabaseConfig` |

## Gates and real-path checks

- Migration modules (FS-010/011/012a/012b): dry run prints target and DDL; tests assert refusal of
  `openbb_fmp_cache_test` before connect; owner-run dry run on the owner PC is the real-path check (output attached
  to G2, counts only).
- Repository/normalizers (FS-013/014/015): rebuild-from-payload and determinism hashes on fixtures.
- APIs/provider (FS-019/020/021): network-denied contract suites; import-boundary tests; `capability_policy.json`
  entries with financial routes deny-for-AI.
- Privacy (FS-018): canary suite over captured model requests.

### G2 checklist (#1563)

1. Decimal precision P1-P4 in [data-model.md](data-model.md) section 1.2 re-verified against the committed FS-006
   snapshot and G1 observations (largest observed scale per field).
2. Cash/core-sweep counted-once rule and basis semantics (per unit vs total) confirmed from G1.
3. Identity, dedupe (identity_key, content hash), correction (revision) and complete-empty snapshot behaviour
   signed off.
4. Legacy dispositions (data-model section 4) and the cutover protocol approved.
5. Grant script reviewed; pre-apply audit ([privileges.md](privileges.md) section 4) clean.
6. Dry-run DDL output reviewed; migrations approved for apply.

## Open questions (owner/lead confirm at G2)

- **Q1** Approve the decimal types (R2) or widen after G1 observations.
- **Q2** Legacy `Portfolio_Positions` zero defaults: accept "imported as value 0 with legacy-defaultable lineage
  flag", or import zeros in `cost_basis_total`/`avg_cost_basis` as `absent`?
- **Q3** If the FMP principal holds `*.*` or wildcard grants today, approve narrowing it before the new schemas exist.
- **Q4** Cutover timing (R8) and whether `equity_*` and `bank_transactions` migrate in a later milestone or stay views.
- **Q5** Payload key custody (where the AES and HMAC keys live on the owner PC) and backup handling (PRD 15.4).
- **Q6** Is `cryptography` acceptable as a dependency if not already present?

## Complexity Tracking

None.

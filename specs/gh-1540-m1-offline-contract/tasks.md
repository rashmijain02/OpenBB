---
description: "Task list for M1 offline database and API contract (epic #1540)"
---

# Tasks: M1 offline database and API contract

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md), [privileges.md](privileges.md)

**Tests**: Required. Every code task starts with a failing test and records one mutation the tests catch
(program brief, binding acceptance). All runs isolated: temp HOME, dead `DB_*`/`MYSQL_*`, sockets blocked,
throwaway schemas or SQL-text assertions only. Inner loop `-Cluster fs`; gate `-Cluster component` (+ `policy` for
MCP-inventoried routes).

**Tracking**: Status lives on Project 1, not here. Each group below is one FS GitHub issue (one worktree, one
branch, one PR). `tasks.md` is a committed plan.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: can run in parallel with other [P] tasks of a different issue once dependencies are met.
- Paths are repository-relative. `PU` = `openbb_platform/tools/portfolio_utils/portfolio_utils`;
  `PT` = `openbb_platform/tools/portfolio_utils/tests`. Package paths under them are planned (plan.md).

## Dependency order (from the issue graph)

```text
FS-001 #1541 (decided) ─┬─> FS-006 #1546 ─┬─> FS-007 #1547 ─> FS-008 #1548
                        │                 ├─> FS-014 #1555, FS-015 #1556
                        │                 └─> FS-018 #1559 (also needs FS-002 #1542 D5)
                        └─> FS-009 #1549 (this spec; needs FS-006 snapshot to close P1-P4)
FS-009 ─┬─> FS-010 #1550 ─> FS-013 #1554 (also FS-006)
        └─> FS-011 #1551 ─┬─> FS-012a #1552 ─> FS-012b #1553
                          ├─> FS-016 #1557
                          └─> FS-017 #1558
FS-012b + FS-018 ─> FS-019 #1560
FS-013 + FS-017  ─> FS-020 #1561
FS-019 + FS-020  ─> FS-021 #1562
G1 #1545 + FS-009/010/012b/014/015/018/019/021 ─> FS-022 G2 #1563
```

---

## Phase 1: Setup (shared harness)

### FS-006 #1546 (pin SDK + OpenAPI snapshot, fixtures, isolation harness) [US2]

- [ ] T001 [US2] Vendor the OpenAPI snapshot with source URL/date under `PT/snaptrade/fixtures/openapi/`; pin SDK version and hash (no install by planner).
- [ ] T002 [US2] Socket-blocking + temp HOME + dead DB pytest fixture; test proves a socket call fails.
- [ ] T003 [US2] Synthetic fixtures (accounts, positions/all, balances/v2, paginated transactions, orders, tax_lots, disabled-connection 200, 429/401/5xx, PRD 18 edge cases) with defined canary values; include max-scale decimals for each MONEY/UNITS/PRICE/RATE field (data-model 1.2).
- [ ] T004 [US2] Fixture schema-conformance test against the pinned snapshot.

---

## Phase 2: Foundational (schemas and roles; blocks all stories)

### FS-009 #1549 (this design)

- [x] T005 Data model, legacy dispositions and decimal justification in `specs/gh-1540-m1-offline-contract/data-model.md`.
- [x] T006 Roles, sample grants and schema-resolution rules in `specs/gh-1540-m1-offline-contract/privileges.md`.
- [ ] T007 After FS-006 lands: re-verify P1-P4 against the committed snapshot and amend data-model 1.2 (lead dispatch; small docs follow-up).

### FS-010 #1550 (mirror DDL, dry-run default) [US1]

- [ ] T008 [US1] Red tests: dry run prints DDL + target and executes nothing; `--apply` required; `openbb_fmp_cache_test`/`openbb_fmp_cache` refused before connect; idempotent re-run (SQL-text assertions + throwaway schema).
- [ ] T009 [US1] Migration module in `PU/snaptrade_cache/` creating all data-model section 2 tables, keys, `VSTATE` columns and freeze triggers on committed batches/revisions.
- [ ] T010 [US1] Mirror-side grant script (`pdp_sync_writer`, `pdp_mirror_reader`, `pdp_payload_reader`, publisher's mirror SELECTs) as dry-run output; test asserts no DELETE, no `*.*`, no payload SELECT for publisher/mirror reader.

### FS-011 #1551 (canonical core) [US1]

- [ ] T011 [US1] Red tests as T008 for `openbb_portfolio`; every table has `owner_id`; opaque `ID` PKs; remote ids only in alias tables.
- [ ] T012 [US1] Migration module in `PU/portfolio_db/` for data-model 3.1-3.4 (ownership, consent, epochs, bindings, accounts, links, classifications, annotations, portfolios, groupings, instruments).
- [ ] T013 [US1] Canonical-side grant script (`pdp_publisher`, `pdp_owner_control`, `pdp_reader` with `secret_ref` column excluded, `pdp_legacy_importer`, locked `pdp_view_definer`); test asserts FMP/AI/widget principals get nothing.
- [ ] T014 [US1] Connection factory: per-component settings, required DB name, `SELECT DATABASE()` check, FMP-schema refusal; AST test that `PU/portfolio_db/` and `PU/snaptrade_cache/` never import `openbb_fmp_cached`.

### FS-012a #1552 (canonical fact tables) [US1]

- [ ] T015 [US1] Red tests + migration for data-model 3.5-3.9 (snapshots, balances, positions, activities, revisions, source links, transfer links, orders, executions, lots, valuation); complete-empty parent records; `valid_as_of` + `observed_at`.

**Checkpoint**: schemas and roles designed in code, dry-run only.

---

## Phase 3: User Story 2 - source mirror (P1)

### FS-007 #1547 (adapter core) and FS-008 #1548 (pagination, retry, cost guard)

- [ ] T016 [P] [US2] FS-007: allowlisted read operations, trade/transfer denial before network, personal-key mode only, import-boundary test, canary test for signatures/secrets in `PU/snaptrade/`.
- [ ] T017 [US2] FS-008: envelope/pagination completeness (partial = incomplete), bounded retry with Retry-After, disabled-connection 200 detection, billable operations refused (tax-lot add-on, recent orders, manual refresh).

### FS-013 #1554 (mirror repository)

- [ ] T018 [US2] Red tests: full page set + coverage commit atomically; incomplete never complete; replay adds no revision; changed content adds a revision.
- [ ] T019 [US2] Encrypted, HMAC-addressed payloads with observation lineage; sanitized request params (no auth headers, signatures, portal tokens).
- [ ] T020 [US2] Rebuild typed tables from payloads (AT-29) with identical `content_sha256`; storage-threshold pause; FMP prune jobs provably cannot target the brokerage schemas.

## Phase 4: User Story 3 - normalization (P1)

- [ ] T021 [P] [US3] FS-014 #1555: accounts, instruments, positions, balances v2 normalizer; Decimal-only via `parse_float=Decimal`; overflow/excess scale rejected per data-model 1.2; buying power never cash; no cross-currency sums; position basis never a lot; deterministic output hash.
- [ ] T022 [P] [US3] FS-015 #1556: activity normalizer; signed effects preserved; date-only stays date-only; unknown types staged; identity_key (id or fingerprint + occurrence); replay vs correction candidate.

## Phase 5: User Story 6 - AI exclusion (P1)

- [ ] T023 [US6] FS-018 #1559: privacy classification propagates via `privacy_classifications`; server-side denial before retrieval; widget retrieval-disable metadata; D5 status allowlist; canary test over captured model requests.

## Phase 6: User Story 7 - legacy facts as a source (P2)

### FS-012b #1553 (publication/lineage tables, legacy migration, compat views)

- [ ] T024 [US7] Migration for data-model 3.10-3.11 (decisions, receipts, generations with `effective_marker`, lineage, privacy classifications, `legacy_import_runs`).
- [ ] T025 [US7] Legacy importer for `Portfolio_Positions`, `account_activity`, `open_lots`, `realized_lots`, owner config and account register per data-model section 4; SELECT-only on legacy (SQL-text test); idempotent re-run inserts zero rows; checksums unchanged.
- [ ] T026 [US7] Compat views `legacy_equity_grants`, `legacy_equity_vests`, `legacy_bank_transactions` (definer views) in `openbb_portfolio` (`compat_portfolio_positions` moved to the publisher, #1569); legacy CSV regression suite unchanged.

## Phase 7: User Story 5 - consent and mapping (P2)

- [ ] T027 [P] [US5] FS-016 #1557: account discovery and mapping engine; new accounts default excluded; no label/last-four merge; reconnect creates a continuity review; history kept; masking via `PU/import_wizard/masking.py`.
- [ ] T028 [P] [US5] FS-017 #1558: consent record, policy epoch increments, owner auth + CSRF on mutating routes, enqueue-only `POST sync-jobs` writing `source_sync_runs` (queued).

## Phase 8: User Story 4 - DB-only read APIs (P2)

- [ ] T029 [US4] FS-019 #1560: `/api/v1/portfolio` envelope, decimal strings, six `cache_state` values, generation-bound cursors, as_of/observed_before stability, scope without existence leaks, DB outage = retryable unavailable; import-boundary test.
- [x] T030 [US4] FS-020 #1561: restricted mirror API (unaccepted label, no payload without `pdp_payload_reader`, no full ids, zero upstream calls). Contract: [contracts/mirror-read-api.md](contracts/mirror-read-api.md).
- [ ] T031 [US4] FS-021 #1562: `openbb_platform/providers/snaptrade_cached/` DB-only provider; no fmp `base_cached` wrappers; network-denied contract suite; `capability_policy.json` entries, financial routes deny-for-AI; catalog hash refreshed.

## Phase 9: User Story 8 - G2 (P1)

- [ ] T032 [US8] FS-022 #1563: lead assembles the plan.md G2 checklist evidence; owner signs off and approves migrations for apply.

## Parallel opportunities

- After FS-006: FS-007, FS-014, FS-015, FS-018 in parallel.
- After FS-011: FS-012a, FS-016, FS-017 in parallel.
- FS-010 and FS-011 in parallel once this spec is accepted.

## Requirement coverage

| Requirement | Tasks |
|---|---|
| FR-001 | T009, T012, T015 |
| FR-002, FR-003 | T008, T011, T014 |
| FR-004 | T009, T018 |
| FR-005 | T009, T015, T018 |
| FR-006, FR-007, FR-008 | T003, T009, T015, T021, T022 |
| FR-009 | T011, T012 |
| FR-010 | T015, T024, T029 |
| FR-011 | T014 |
| FR-012 | T010, T013 |
| FR-013 | T025, T026 |
| FR-014 | T016, T019 |
| FR-015 | T029, T030, T031 |
| FR-016 | T029 |
| FR-017 | T023 |
| FR-018 | T020 |
| FR-019 | T012, T027 |
| FR-020 | T002 and every red-test task |
| SC-001 | T005 |
| SC-002 | T008, T011, T015, T024 |
| SC-003 | T020 |
| SC-004 | T021, T022 |
| SC-005 | T016, T019, T023 |
| SC-006 | T029, T031 |
| SC-007 | T010, T013, owner audit (privileges.md section 4) |
| SC-008 | T025 |

# Privileges and schema resolution (FS-009, #1549)

Status: **Draft for G2** (#1563). Text only: nothing here is executed by an agent. The owner applies grants on the
owner-PC MySQL 8 instance after G2 approves them. Passwords come from the owner's secret store and are never
written into the repo, logs or this document.

## 1. Principles

- One MySQL **user per process**, each holding exactly one **role**, activated with `SET DEFAULT ROLE` so no
  code calls `SET ROLE`.
- Least privilege by table, and by **column** where a role must move state on otherwise immutable rows.
- No role gets `DELETE` on evidence or canonical fact tables. Erasure (PRD 15.5) is a separate owner-run
  procedure with its own temporary grant, outside M1.
- Accounts are bound to `localhost` / `127.0.0.1` only (no LAN listener for these principals).
- The FMP cache principal, the AI service principal and widget/reader principals of other apps get **no grant**
  on `openbb_snaptrade_cache` or `openbb_portfolio`.
- MySQL cannot do row-level security. Owner/account scope (`owner_id`) is enforced in the repositories and API
  (mandatory predicate, tested); grants bound the blast radius at table level.

## 2. Roles

| Role | Process | `openbb_snaptrade_cache` | `openbb_portfolio` | Legacy schema |
|---|---|---|---|---|
| `pdp_sync_writer` | connector worker (FS-024 sync, FS-013 repository) | SELECT, INSERT per mirror table (never `schema_migrations`, which is migrator-only); column UPDATE on run/coverage/batch state and `last_observed_at` | SELECT on `consent_policies`, `policy_epochs`, `connector_bindings`, `account_source_links` (scope check before fetch); erasure gate (#1580, #1637): column SELECT on `erasure_tombstones (id, owner_id, provider, binding_id, secret_ref_sha256, preview_sha256, erased_at)` (never `erased_counts`; `migrate_erasure` READ_ROLES) and `erasure_ledger_anchors (owner_id, entry_count, tail_sha256)` (`migrate_erasure_hardening`) | none |
| `pdp_publisher` | normalizer + reconciliation + publisher (FS-014/015 run inside it; FS-027..029) | SELECT on typed mirror tables, `source_fetch_coverage`, `source_capabilities`, `source_snapshot_batches`; **no** `source_payloads` | SELECT, INSERT on fact, lineage, receipt and generation tables; column UPDATE on `canonical_generations` (`effective_marker`, `superseded_at`) and `activities` (`status`, `effective_revision_id`); SELECT only on decision tables (no INSERT on `reconciliation_decisions` since #1606: `pdp_reconciler` writes them; `migrate_publisher_decision_revoke`, #1670, revokes the legacy table-level INSERT). Inside the publish transaction a locking read refuses the batch when any hold or rejection names the same `candidate_ref`, so an owner decision recorded after the approval wins (the one tolerated non-accepted row is the engine's `rejected` + `cancelled_at_source` record for a cancelled revision; an owner rejection always wins). Connector fence (#1579): column SELECT on `connector_bindings (id, owner_id, provider, state)` (never `secret_ref`) and `consent_policies (id, owner_id, provider, approved_at, revoked_at)`, read `FOR SHARE` inside the publish transaction so a paused, disconnected or not-ready binding, or revoked or expired consent (by `approved_at`), refuses the batch. Source-link fence (#1630): column SELECT on `account_source_links (owner_id, account_id, source_kind, link_state, active_marker)`, read `FOR SHARE` in the same transaction, so a connector candidate whose account has no open `included` link of its `source_kind` is refused (`source_link_missing` / `source_kind_mismatch`; emitted by `migrate_connector_guards`, which with its phase-2 grants must be applied BEFORE deploying this publisher code, or every connector publish fails closed). Erasure fence (#1580, #1637; runs right after the chain lock and **before** the replay lookup, so a retry of a candidate committed before an erasure or against a tampered ledger is refused, never reported as `already_published`; the duplicate-key replay path runs it too): column SELECT on `erasure_tombstones (id, owner_id, provider, binding_id, secret_ref_sha256, preview_sha256, erased_at)` (never `erased_counts`; emitted by `migrate_erasure`) and `erasure_ledger_anchors (owner_id, entry_count, tail_sha256)` (emitted by `migrate_erasure_hardening`), read `FOR SHARE` in the same transaction together with the binding ids from the `connector_bindings` grant above, so a restored database missing a ledger tombstone (`restore_fence_closed`), an erased binding (`connector_erased`) or a ledger that does not extend the anchor (`ledger_truncated` / `ledger_replaced`) refuses the batch. In-force intervals (#1643, `migrate_generation_intervals`): SELECT, INSERT and column UPDATE `(in_force_to)` on `canonical_generation_intervals` (after the chain lock, the open interval is read `FOR UPDATE`, closed and the new one opened). Revision lifecycles (#1683, `migrate_activity_lifecycle`): INSERT on `activity_revision_lifecycles`, one row per new activity revision after the pointer compare-and-set. Auto-publish (#1578): for a `decided_by='auto_policy'` approval it also reads the decision's `approval_policies` row `FOR SHARE` (existing SELECT on decision tables) and refuses with `approval_policy_ended` unless `effective_to IS NULL`, so a pause (which ends rows but does not bump the epoch) or a revoke also stops decisions persisted before it | none |
| `pdp_legacy_importer` | legacy migration (FS-012b) | none | SELECT, INSERT on the tables it seeds (households, memberships, accounts, links, classifications, groupings, instruments, aliases, fact, lineage, receipts) and `legacy_import_runs` | SELECT on the named legacy tables only |
| `pdp_legacy_publisher` | legacy CSV generations step (#1625, owner decision G2 option a, `publish/legacy_generations.py`), operator CLI and the importer's `--publish-generations`; `PDP_LEGACY_PUBLISHER_DB_*`; no per-publish approval | none | exactly the text of `python -m portfolio_utils.portfolio_db.publish.legacy_generations --emit-grants`: `GRANT SELECT (id, label) ON openbb_portfolio.owners`; `GRANT SELECT (id, owner_id, account_id, resource, source_kind, valid_as_of, observed_at, completeness, row_count, source_ref, adapter_version) ON openbb_portfolio.account_snapshots` (header only: never `candidate_sha256`, no position rows, no amount column); `GRANT SELECT, INSERT ON openbb_portfolio.canonical_generations`; `GRANT UPDATE (effective_marker, superseded_at) ON openbb_portfolio.canonical_generations`; `GRANT SELECT (id, owner_id, source_kind, target, candidate_sha256), INSERT ON openbb_portfolio.ingest_receipts`; `GRANT INSERT ON openbb_portfolio.source_lineage`; `GRANT INSERT ON openbb_portfolio.privacy_classifications`; `GRANT SELECT, INSERT ON openbb_portfolio.canonical_generation_intervals`; `GRANT UPDATE (in_force_to) ON openbb_portfolio.canonical_generation_intervals`. No DELETE, no decisions, no facts, no legacy schema, no `GRANT OPTION`, no `*.*`. **Equivalent power:** table-level INSERT on `canonical_generations` and `ingest_receipts` plus UPDATE `(effective_marker)` lets a holder who bypasses the code insert any receipt and generation (any `snapshot_id`, `source_kind`, `approval_ref`) and move the effective pointer of any chain, so at the SQL level this role has the same publication power as `pdp_publisher`: the code checks (only `legacy_unverified` snapshots carrying the importer's `legacy_import/<n>` adapter marker, only chains no other source wrote, never backwards, approval NULL) are not enforced by the database. Treat its account like `pdp_publisher`'s. Residual risk: a trigger cannot tell which account inserts, so any role with INSERT on `account_snapshots` (`pdp_legacy_importer`, `pdp_publisher`) can plant a `legacy_unverified` snapshot with the marker that this step then publishes, still labelled `legacy_unverified` (blocking; drift and rebalance stay blocked) | none |
| `pdp_reconciler` | FS-027 decision persister (#1606): writes engine decisions under the publishers' `revision_ref` | none | SELECT and a column-restricted INSERT on `reconciliation_decisions` (exactly the persister's columns, never `owner_review_sha256`, #1571; writes `decided_by='auto_policy'` rows only, never owner rows; no UPDATE or DELETE, so persisted owner, held and rejected rows are never rewritten); SELECT on `approval_policies` and `policy_epochs`. Emitted by `migrate_publication` and `migrate_compat` `--emit-grants`. Auto-publish gate (#1578, `policy/auto_publish.py`, `migrate_auto_publish`): column UPDATE `approval_policies (effective_to, ended_reason)` only, to pause a scope (the trigger lets an UPDATE only end an open row, never reopen or change it; a second trigger fixes `ended_reason` to `revoked_by_owner`, `superseded` or `paused:<pausing class>` and allows `paused:*` only on an auto-mode row, so the gate can never end a manual row with a pause and a pause stays distinguishable from a revoke; the owner and gate roles share the column grant and a trigger cannot tell them apart), and column SELECT `consent_policies (id, owner_id, provider, approved_resources, revoked_at)` to detect a permission or capability change; no INSERT on policies or epochs. Refs are derived from the publisher candidate and checked against the engine (lineage, revision, account, content). A trigger refuses a non-deferred `auto_policy` row unless it names a policy of the same owner in the right mode: `auto_source_cancellation` for a source cancellation, `auto_within_tolerance` otherwise; held (`deferred`) rows need none. A trigger cannot tell which account inserts (`CURRENT_USER()` in a trigger is its definer), so "only this account writes `auto_policy` rows" rests on a column this role alone may write: since #1645 (`migrate_auto_decision_guard`) every `auto_policy` row must carry a JSON-object `tolerance`, which the persister always writes (it refuses `tolerance_missing` before the database would) and neither owner role can name. A pre-#1606 table-level INSERT of `pdp_publisher` on `reconciliation_decisions` is not revoked by any migration yet: see the follow-up for the legacy pdp_publisher INSERT revoke | none |
| `pdp_owner_control` | import-wizard control plane (FS-016/017) behind owner session + CSRF, and the operator connector CLI (#1646, `connector_cli`; see "Operator connector CLI (#1646)") | INSERT on `source_sync_runs` (enqueue only); SELECT on status columns of `source_sync_runs` | SELECT, INSERT on consent, epochs, lifecycle events, account links; SELECT only (no INSERT: no code creates a binding as this role; `migrate_owner_control_binding_insert_revoke`, #1678, revokes the legacy table-level INSERT) on bindings; column UPDATE only (a pre-#1611 table-level UPDATE on consent, bindings and links is revoked by `migrate_owner_control_update_revoke`, #1674) on `consent_policies (revoked_at)` (#1677: trigger `trg_consent_policies_revoked_bu` makes a revocation final: set once from NULL, never changed), `connector_bindings (state, secret_ref, disconnected_at)` (#1579: local disconnect locks `secret_ref` and stamps `disconnected_at`; reconnect sets a new `secret_ref`; #1630: trigger `trg_connector_bindings_bu` refuses resetting a `locked:<ref>` back to the ref it locked, case-insensitively, and `trg_connector_bindings_bi` refuses inserting a binding whose `secret_ref` is a locked ref of the same owner and provider), `account_source_links (effective_to, link_state, active_marker)` and the trigger-frozen `policy_epochs (changed_at)` (locking read); SELECT, INSERT, UPDATE on classifications/annotations, portfolios, assignments, groupings, precedence; SELECT, INSERT and only column UPDATE on approval policies (`migrate_publication` grants `(effective_to)`, never table UPDATE, so a re-run cannot widen it; `migrate_auto_publish`, #1578, adds `ended_reason` and grants `(effective_to, ended_reason)`): the owner creates auto-publish policy versions bound to explicit accounts (a trigger refuses an auto row without `account_id`) and can only end a row, never reopen it; SELECT and a column-restricted INSERT on reconciliation decisions, no UPDATE (the #1611 mapping repository's columns only: never `owner_review_sha256`, `approval_policy_id` or `tolerance`; with `migrate_owner_decisions` applied the trigger admits its owner rows only as `account_mapping` rows on a `snaptrade:` source-account ref, so it cannot approve a sync batch, #1571; with `migrate_auto_decision_guard` applied it cannot write a held `auto_policy` row either, since that needs `tolerance`, #1645); SELECT on facts needed for review; account mapping (#1611): INSERT on `accounts`, SELECT, INSERT on discoveries, rejections, mapping profiles, review items and append-only mapping decisions, column UPDATE on discovery refresh columns and review-item resolution; erasure reads (#1580, #1637): column SELECT on `erasure_tombstones (id, owner_id, provider, binding_id, secret_ref_sha256, preview_sha256, erased_at)` (never `erased_counts`; `migrate_erasure` READ_ROLES) and `erasure_ledger_anchors (owner_id, entry_count, tail_sha256)` (`migrate_erasure_hardening`) | none |
| `pdp_owner_reviewer` | owner review of API sync batches (#1571, `publish/owner_decisions.py`) behind the import wizard's owner session + CSRF; `PDP_OWNER_REVIEW_DB_*` | none | SELECT and a column-restricted INSERT on `reconciliation_decisions` (exactly the writer's columns; no `approval_policy_id` or `tolerance`, so it cannot forge a non-deferred `auto_policy` acceptance, nor, with `migrate_auto_decision_guard` applied, a held `auto_policy` row, #1645); SELECT on `policy_epochs`; no UPDATE or DELETE. The only writer of `decided_by='owner'` rows, each carrying `owner_review_sha256` (the reviewed candidate hash) and the current policy epoch. Emitted by `migrate_owner_decisions --emit-grants`, which also adds the trigger that requires the review hash on owner rows (except #1611 `account_mapping` rows, which must name a `snaptrade:` source account and carry no hash) and forbids it on others and a trigger that refuses every UPDATE of a decision. **Rollout:** apply its `--emit-grants=tables` text immediately after `--apply`; in between, the trigger definer cannot read the new column and every decision INSERT (the #1606 persister's too) fails with 1143. A hold is final for the reviewed candidate unless the owner releases it for the same ref and the same reviewed hash (#1626; labelled "hold (final for this candidate unless the owner releases it)", confirmed with `confirm_final: true`); a release is an owner `released` row through the same column INSERT, refused by `migrate_hold_release` without an unreleased owner hold of that hash. Owner decision 2026-12-18: a release clears the hold; once every owner hold on a ref is released the ref is unblocked (a newer, never-held candidate is not blocked by an older released hold), while any unreleased hold of any hash still blocks every candidate of that ref, and a candidate still needs an owner approval bound to its own hash | none |
| `pdp_reader` | canonical read API `/api/v1/portfolio` (FS-019) and `snaptrade_cached` provider (FS-021) | none | SELECT on canonical tables and compat views (including `canonical_generation_intervals`, #1643, for as-of reads, and `activity_revision_lifecycles`, #1683), plus column SELECT `erasure_tombstones (owner_id, erased_at)` (#1683: the as-known-at pre-#1643 erasure flag) and `(erasure_era)` (#1751, step 19); never `erased_counts`; **no** access to `connector_bindings.secret_ref` (column grant excludes it) | none (compat views run as definer) |
| `pdp_mirror_reader` | restricted mirror read API (FS-020) | SELECT on typed mirror tables, coverage, capabilities, sync runs; **no** `source_payloads` | none | none |
| `pdp_payload_reader` | owner-authorized raw evidence retrieval (separate restricted role, PRD 13.6) | SELECT on `source_payloads`, `source_payload_observations` | none | none |
| `pdp_view_definer` | **locked** account, definer of compat views | none | schema-wide SELECT on `openbb_portfolio`, needed only by compat views that read canonical tables (the publisher's `compat_portfolio_positions` / `compat_portfolio_basket`, #1569); **not** granted by the FS-012b migration. **Owner decision at G2** (see note below) | SELECT on `equity_grants`, `equity_vests`, `bank_transactions` (column-level) |
| `pdp_view_creator` | role used by the view migration only | none | CREATE VIEW, SET_ANY_DEFINER (global), CREATE/SELECT/INSERT on `schema_migrations` | SELECT on the same legacy columns as the definer |
| `pdp_eraser` | owner-confirmed local erasure (FS-039, #1580), import-wizard process only, `PDP_ERASER_DB_*` | the **only** `DELETE` in the mirror, table by table on the binding-scoped tables, their batch children and `source_payload_observations`, with column SELECT on keys only (`id`, `binding_id` / `batch_id` / `payload_id`, `sync_run_id`); SELECT, INSERT on `source_erasures`; `source_payloads` column SELECT `(id, erased_at)` and UPDATE `(ciphertext, erased_at)` (crypto-shred, never DELETE, never reads ciphertext) | the **only** `DELETE` in the schema, table by table on SnapTrade-derived outputs (`ERASER_DELETE_TABLES` in `migrate_erasure`) with column SELECT on keys and filter columns only; column SELECT on `connector_bindings (id, owner_id, provider, state)`, `accounts (id, owner_id, masked_label)`, `account_source_links` and `ingest_receipts` keys; UPDATE `(status)` on `ingest_receipts`, `(effective_marker, superseded_at)` on `canonical_generations`; SELECT, INSERT on `erasure_tombstones`; #1637: column SELECT `(owner_id, activity_id)` and INSERT on `erasure_activity_marks`, column SELECT `(owner_id, entry_count, tail_sha256)`, INSERT and column UPDATE `(entry_count, tail_sha256, anchored_at)` on `erasure_ledger_anchors`; #1643: SELECT, INSERT and column UPDATE `(in_force_to, generation_id)` on `canonical_generation_intervals` (affected chain heads locked `FOR UPDATE` first, with the grants above); #1683: column SELECT `(owner_id, revision_id)` on `activity_revision_lifecycles` (its DELETE there is revoked by #1704: the rows go by the FK cascade of their revisions' delete) | none |
| `pdp_pointer_rollback` | owner-approved pointer rollback (#1640, PRD 21 step 3, `publish/pointer_rollback.py`): the import wizard's owner routes behind bearer token + owner session (GET listing) and bearer token + owner session + CSRF (POST), and the operator CLI; `PDP_POINTER_ROLLBACK_DB_*` | none | SELECT, INSERT on `pointer_rollback_decisions` (triggers refuse UPDATE and DELETE; no UPDATE or DELETE grant); SELECT and column UPDATE `(effective_marker, superseded_at)` on `canonical_generations` (its `FOR UPDATE` locking reads need both; never table UPDATE); column SELECT on `ingest_receipts (id, owner_id, source_kind, status, approval_ref)`, `account_snapshots (id, owner_id, completeness, row_count)` (chain listing only), `reconciliation_decisions (id, owner_id, candidate_ref, outcome, decided_by, discrepancy_class)`, `erasure_tombstones (id, owner_id, provider, binding_id)`, `connector_bindings (id, owner_id, provider, state)` and `account_source_links (owner_id, account_id, source_kind, link_state, active_marker)` (connector fence, PRD 21 steps 1-2) and, with `migrate_erasure_hardening` (#1637), `erasure_ledger_anchors (owner_id, entry_count, tail_sha256)` (the publishers' erasure fence it reuses for SnapTrade targets); receipt, decision, tombstone, anchor, binding and link reads are `FOR SHARE` like the publishers'; SELECT, INSERT and column UPDATE `(in_force_to)` on `canonical_generation_intervals` (#1643, `migrate_generation_intervals`); no amount column, no DELETE, no LOCK TABLES. Emitted by `migrate_pointer_rollback --emit-grants` | none |
| `pdp_generation_verifier` | read-only rebuild verifier (#1649, SC-017, `portfolio_db/rebuild_verifier.py`), operator CLI only; `PDP_VERIFIER_DB_*`. The verifier user also holds all of `pdp_reader` and `pdp_mirror_reader` (including their amount, price and quantity columns), nothing else | none of its own (typed mirror rows and `source_snapshot_batches` come from `pdp_mirror_reader`; never `source_payloads`) | column SELECT only: `ingest_receipts (id, owner_id, candidate_sha256, source_kind, target, approval_ref, record_counts, status)`, `reconciliation_decisions (id, owner_id, candidate_ref, outcome, decided_by, owner_review_sha256)`, `source_lineage (owner_id, canonical_table, canonical_ref, source_kind, source_ref, normalizer_version, receipt_id)`, `erasure_tombstones (id, owner_id, binding_id)`; facts, generations, account links and instrument aliases come from `pdp_reader`. This role adds no amount column of its own, but the verifier user reads amounts through `pdp_reader` and `pdp_mirror_reader` (it rebuilds hashes over them; its output never prints them). No INSERT, UPDATE, DELETE or locking read; every statement runs in `START TRANSACTION READ ONLY` and is rolled back. Emitted by `python -m portfolio_utils.portfolio_db.rebuild_verifier --emit-grants` (apply after the publication, owner-decision and erasure migrations) | none |
| `pdp_migrator` | owner-run DDL migrations (FS-010/011/012a/012b) | CREATE, ALTER, INDEX, CREATE VIEW, TRIGGER, REFERENCES; SELECT, INSERT on `schema_migrations` (only role with access); (phase 2) column SELECT that its triggers read as their definer: `source_snapshot_batches (id, committed_at, completion_state, content_sha256, row_count)`; `batch_id` on `source_balance_snapshots`, `source_position_snapshots`, `source_tax_lot_snapshots`; `source_payload_observations (id, payload_id, batch_id, sync_run_id, page_locator, observed_at, created_at)`; erasure guards (#1580, `migrate_mirror_erasure`): `source_erasures (binding_id)`, `source_sync_runs (id, binding_id)`, `source_snapshot_batches (id, binding_id, committed_at)`, `binding_id` on `source_fetch_coverage`, `source_connections`, `source_accounts`, `source_account_aliases`, `source_transactions`, `source_order_observations`, `source_capabilities`, and full SELECT on `source_payloads` | same, plus (phase 2) column SELECT that its triggers read as their definer: `account_snapshots (id, completeness)`; `snapshot_id` on `balances`, `position_snapshots`, `open_lot_snapshots`; `approval_policies (id, owner_id, mode)`, and with `migrate_auto_publish` (#1578) `approval_policies (id, owner_id, account_id, resource, mode, tolerance, effective_from, policy_epoch, effective_to, ended_reason)` plus, in its phase 1 (before `--apply`), `(owner_id, account_id, mode, effective_to)` for the preflight that refuses `--apply` while an open auto row has no `account_id`; `reconciliation_decisions (owner_id, decided_by, approval_policy_id, owner_review_sha256)`; `connector_bindings (owner_id, provider, secret_ref)` (#1630 lock triggers; `secret_ref` is a secret-store name, never a value); erasure delete guards (#1580, `MIGRATOR_GUARD_COLUMNS` in `migrate_erasure`): `account_snapshots (id, source_kind)`, `activity_source_links (activity_id, source_kind)`, `source_lineage (source_kind)`, `snapshot_id` on `balances`, `position_snapshots`, `open_lot_snapshots`, `canonical_generations (id, receipt_id, snapshot_id)`, `ingest_receipts (id, source_kind)`, `realized_lots (generation_id)`, `activity_revisions (id, generation_id)`, `activities (id)`, `transfer_links (out_activity_id, in_activity_id)`, `privacy_classifications (subject_table, subject_ref)`; #1637 (`MIGRATOR_GUARD_COLUMNS` in `migrate_erasure_hardening`) adds `activities (id, owner_id)`, `erasure_activity_marks (owner_id, activity_id)` and `erasure_ledger_anchors (owner_id, entry_count, tail_sha256)`; #1643 (`migrate_generation_intervals`): SELECT on `canonical_generation_intervals`, `generation_interval_backfill_closed` and `generation_interval_backfill_sessions` and column SELECT `canonical_generations (id, owner_id, account_id, resource, generation_no)` (its INSERT trigger reads them), and until the required post-backfill revoke, INSERT on the intervals, INSERT and column UPDATE `(closed_at)` on the backfill sessions, plus the backfill's column SELECTs on `canonical_generations`, `pointer_rollback_decisions` and `erasure_tombstones`; #1683 (`migrate_activity_lifecycle`): SELECT on `activity_revision_lifecycles`, `activity_lifecycle_backfill_closed` and `activity_lifecycle_backfill_sessions`, column SELECT `activity_revisions (id, owner_id, activity_id, generation_id, supersedes_revision_id)`, `activities (id, owner_id, effective_revision_id, status)` and `canonical_generations (id, owner_id, account_id, resource, generation_no)` (its INSERT trigger), and until the required post-backfill revoke, INSERT on the lifecycles, INSERT and column UPDATE `(closed_at)` on its sessions and the column SELECTs on the `activities` header columns (the hashed `activity_revisions` columns stay: #1673's trigger reads them) | none (never DDL) |

**Auto-publish known gaps (#1578).** (1) Snapshot corrections are not detected yet: the gate counts
`corrections=0` for every positions snapshot, so a positions restatement does not pause the scope on
`material_correction` (the row limit and engine threshold breaches still do). (2) Nothing in production calls the
gate (`policy.auto_publish.auto_publish_activities` / `auto_publish_snapshot`) yet; it is reachable only from tests
until a scheduler wires it in, and `PDP_AUTO_PUBLISH_ENABLED` stays unset (G4, #1581).

`pdp_publisher` also needs SELECT, INSERT on `instruments` and `instrument_source_aliases` (not in the original
contract): a position that matches no instrument links to an `unsupported` instrument row. **Confirm at G2.**

**`pdp_view_definer` schema-wide SELECT (Owner decision at G2).** On MySQL 8.4.13 a view whose definer holds only
table-level SELECT grants on canonical tables fails for a role-based invoker with error 1143 (column or table access
denied); a schema-level `GRANT SELECT ON openbb_portfolio.*` works. The compat views that read canonical tables
therefore need that grant. It is acceptable because the account is `ACCOUNT LOCK` (no login), and no view reads
`connector_bindings.secret_ref` or any other secret column. The FS-012b legacy views read only legacy tables and
need no canonical grant, so this migration does not emit it. Confirm or narrow at G2.

Separation required by PRD 13 "Service placement": the reader has no upstream secret; the sync writer cannot touch
canonical facts or owner approvals; the publisher cannot place orders (no code path exists) and cannot read raw
payloads.

**Source cancellations (owner G2 item, #1606).** A source cancellation is not a tolerance match. Under D4 (manual first) the decision persister does not auto-approve it: it reports `owner_pending` until the owner records an `accepted` decision on the cancelled revision, which the activity publisher accepts. Automatic publication of cancellations needs a separate `approval_policies` row with `mode='auto_source_cancellation'`. It is off by default, and whether to add one is an owner decision at G2.

## 3. Sample statements (text only, illustrative, not exhaustive)

```sql
-- Roles
CREATE ROLE IF NOT EXISTS 'pdp_sync_writer', 'pdp_publisher', 'pdp_legacy_importer',
  'pdp_owner_control', 'pdp_reader', 'pdp_mirror_reader', 'pdp_payload_reader', 'pdp_migrator';

-- Sync writer: append-only mirror, column-limited state updates
-- per mirror table (one GRANT each); NOT a schema-wide grant, so schema_migrations is excluded
GRANT SELECT, INSERT ON openbb_snaptrade_cache.source_accounts TO 'pdp_sync_writer';  -- ... repeated for every source_* table
GRANT UPDATE (state, attempts, counters, error_class, started_at, heartbeat_at, finished_at)
  ON openbb_snaptrade_cache.source_sync_runs TO 'pdp_sync_writer';
GRANT UPDATE (completion_state, page_count, row_count, payload_set_hmac, content_sha256, committed_at)
  ON openbb_snaptrade_cache.source_snapshot_batches TO 'pdp_sync_writer';
GRANT UPDATE (last_observed_at) ON openbb_snaptrade_cache.source_accounts TO 'pdp_sync_writer';
GRANT SELECT ON openbb_portfolio.consent_policies TO 'pdp_sync_writer';
GRANT SELECT ON openbb_portfolio.policy_epochs TO 'pdp_sync_writer';
GRANT SELECT (id, owner_id, provider, secret_ref, state)
  ON openbb_portfolio.connector_bindings TO 'pdp_sync_writer';
GRANT SELECT ON openbb_portfolio.account_source_links TO 'pdp_sync_writer';

-- Publisher: reads typed mirror (not payloads), appends canonical facts
GRANT SELECT ON openbb_snaptrade_cache.source_position_snapshots TO 'pdp_publisher';
GRANT SELECT ON openbb_snaptrade_cache.source_balance_snapshots  TO 'pdp_publisher';
GRANT SELECT ON openbb_snaptrade_cache.source_transactions       TO 'pdp_publisher';
GRANT SELECT ON openbb_snaptrade_cache.source_snapshot_batches   TO 'pdp_publisher';
GRANT SELECT, INSERT ON openbb_portfolio.position_snapshots      TO 'pdp_publisher';
GRANT SELECT, INSERT ON openbb_portfolio.ingest_receipts         TO 'pdp_publisher';
GRANT SELECT, INSERT, UPDATE (effective_marker, superseded_at)
  ON openbb_portfolio.canonical_generations TO 'pdp_publisher';
GRANT SELECT ON openbb_portfolio.approval_policies TO 'pdp_publisher';

-- Legacy importer: SELECT-only on named legacy tables (schema name is a parameter)
GRANT SELECT ON openbb_fmp_cache_test.Portfolio_Positions TO 'pdp_legacy_importer';
GRANT SELECT ON openbb_fmp_cache_test.account_activity    TO 'pdp_legacy_importer';
GRANT SELECT ON openbb_fmp_cache_test.open_lots           TO 'pdp_legacy_importer';
GRANT SELECT ON openbb_fmp_cache_test.realized_lots       TO 'pdp_legacy_importer';

-- Reader: canonical SELECT, secret_ref excluded by column grant
GRANT SELECT ON openbb_portfolio.accounts           TO 'pdp_reader';
GRANT SELECT ON openbb_portfolio.position_snapshots TO 'pdp_reader';
-- #1573: the advisor readers resolve one source per account by the owner's
-- effective-dated precedence. source_precedence holds configuration only
-- (account id, resource, preferred source kind, dates, epoch), never amounts.
-- Emitted by migrate_publication --emit-grants=tables.
GRANT SELECT ON openbb_portfolio.source_precedence  TO 'pdp_reader';
GRANT SELECT (id, owner_id, provider, state, read_only_evidence_at, created_at, disconnected_at)
  ON openbb_portfolio.connector_bindings TO 'pdp_reader';

-- Payload reader: raw evidence only
GRANT SELECT ON openbb_snaptrade_cache.source_payloads TO 'pdp_payload_reader';

-- Locked view definer
CREATE USER IF NOT EXISTS 'pdp_view_definer'@'localhost' ACCOUNT LOCK;
GRANT SELECT ON openbb_fmp_cache_test.equity_grants TO 'pdp_view_definer'@'localhost';
-- CREATE SQL SECURITY DEFINER DEFINER='pdp_view_definer'@'localhost'
--   VIEW openbb_portfolio.legacy_equity_grants AS SELECT ... FROM openbb_fmp_cache_test.equity_grants;

-- One user per process
CREATE USER IF NOT EXISTS 'pdp_sync'@'localhost' IDENTIFIED BY '<from secret store>';
CREATE USER IF NOT EXISTS 'pdp_api'@'localhost' IDENTIFIED BY '<from secret store>';
GRANT 'pdp_sync_writer' TO 'pdp_sync'@'localhost';
GRANT 'pdp_reader' TO 'pdp_api'@'localhost';
SET DEFAULT ROLE 'pdp_sync_writer' TO 'pdp_sync'@'localhost';
SET DEFAULT ROLE 'pdp_reader' TO 'pdp_api'@'localhost';
```

Apply order for `openbb_snaptrade_cache` is the same with one module: `migrate_source_mirror --emit-grants=roles`
(owner), `--apply` as `pdp_migrator`, then `--emit-grants=tables` (owner).

Apply order for `openbb_portfolio` (the per-table grants need the tables to exist; `schema_migrations` must exist
before it can be granted on, so phase 1 has the owner create it):

1. `--emit-grants=roles` of `migrate_core`, `migrate_facts` and `migrate_publication` (phase 1: `CREATE ROLE`,
   migrator grants, owner-created `schema_migrations` plus its `SELECT, INSERT` grant), run by the owner.
2. `--apply` of `migrate_core`, then `migrate_facts`, then `migrate_publication`, as `pdp_migrator` (each later
   one aborts before any DDL if its predecessor's version row is missing), then `migrate_policy_uniqueness --apply`
   (after `migrate_publication`; no grants, #1618).
3. `--emit-grants=tables` of the same three (phase 2: per-table role grants), run by the owner.
4. `migrate_owner_decisions` (#1571, after `migrate_publication`): `--emit-grants=roles` (owner), `--apply` as
   `pdp_migrator`, then its `--emit-grants=tables` text **immediately** (owner); in between, every decision INSERT
   fails with 1143 (see `pdp_owner_reviewer` above).
5. `migrate_decision_immutability` (#1626, after `migrate_owner_decisions`): `--apply` as `pdp_migrator`; no grant
   text (the `BEFORE DELETE` trigger reads no column). Decisions are then never deleted, by any account; erasure is
   unaffected (`pdp_eraser` has no DELETE on `reconciliation_decisions`). Deploy the #1626 publishers only after
   step 4: they read `owner_review_sha256` and, without it, refuse every publish (error 1054, fail closed).
6. `migrate_pointer_rollback` (#1640, after `migrate_erasure_hardening`, #1637): `--emit-grants=roles` (owner), `--apply` as
   `pdp_migrator`, `--emit-grants=tables` (owner), then a rollback user with `pdp_pointer_rollback` as its default
   role. Nothing else depends on it; until then the rollback route answers 503.
7. `migrate_lifecycle_channel` (#1646, after `migrate_core`): `--apply` as `pdp_migrator` only. It adds the
   `channel` and `reason_sha256` columns to `connector_lifecycle_events` (INSTANT), then, as a separately guarded
   statement, the `chk_lifecycle_reason_sha256` CHECK, which on MySQL 8.4 copies the table (`ALGORITHM=COPY`; small
   table, run it in the maintenance window); no grant changes (the role's table-level `SELECT, INSERT` covers new
   columns). The operator connector CLI's `--apply` needs it (its dry run reports `migration_missing`); the wizard
   routes do not.
8. `migrate_generation_intervals` (#1643, after `migrate_pointer_rollback`): `--emit-grants=roles` (owner), `--apply`
   as `pdp_migrator`, `--emit-grants=tables` (owner), deploy the code that writes and reads the intervals (old
   writers stopped), then `--backfill` (dry run) and `--backfill --apply` as `pdp_migrator` immediately, then the
   `--emit-revokes` text (owner, required: it closes the backfill for good, then revokes). Never backfill before the
   deploy (see "Generation in-force intervals").
9. `migrate_auto_decision_guard` (#1645, after `migrate_owner_decisions`): `--emit-grants=roles` (owner) **before**
   `--apply` as `pdp_migrator`; no phase-2 text. Phase 1 grants the migrator `SELECT (decided_by, tolerance)` on
   `reconciliation_decisions` (the column already exists, so there is no 1143 window). The `BEFORE INSERT` trigger
   `trg_reconciliation_decisions_auto_cols_bi` refuses a `decided_by='auto_policy'` row whose `tolerance` is not a
   JSON object. Only `pdp_reconciler` may write `tolerance`, and the #1606 persister always does, so
   `pdp_owner_control` and `pdp_owner_reviewer` can no longer insert a held (`deferred`) `auto_policy` row that would
   block auto-publish for a ref and, since #1626, could never be deleted. Owner rows are unaffected. Existing rows
   are not checked (decisions are immutable); re-run is a no-op.
   Before `--apply`, run the read-only preflight `SELECT COUNT(*) FROM reconciliation_decisions WHERE decided_by='auto_policy' AND (tolerance IS NULL OR JSON_TYPE(tolerance)<>'OBJECT')`; if it is non-zero, the owner reviews those refs (each such row holds auto-publish for its ref and cannot be deleted) and releases each with a hash-bound owner acceptance.
10. `migrate_publisher_decision_revoke` (#1670, after `migrate_publication`): `--emit-grants` (owner), then `--apply` as
   `pdp_migrator` (no DDL; records the version). Its role-phase text is one idempotent `REVOKE IF EXISTS INSERT ON
   openbb_portfolio.reconciliation_decisions FROM 'pdp_publisher' IGNORE UNKNOWN USER`: it drops the table-level
   INSERT the first `migrate_publication` (#1551) granted, which #1606 stopped granting but never revoked, so a
   database provisioned before #1606 no longer lets the publisher write `tolerance` or `owner_review_sha256`. On a
   newer database it only warns. Verify with `SHOW GRANTS FOR 'pdp_publisher'`: SELECT only on that table.
11. `migrate_owner_control_update_revoke` (#1674, after `migrate_core`): `--emit-grants=roles` (owner; only
   `CREATE ROLE IF NOT EXISTS 'pdp_owner_control'`), `--apply` as `pdp_migrator` (no DDL; records the version), then
   `--emit-grants=tables` (owner). For `consent_policies`, `connector_bindings` and `account_source_links` it runs
   `REVOKE IF EXISTS UPDATE ... FROM 'pdp_owner_control' IGNORE UNKNOWN USER` and re-grants the column UPDATE of
   `migrate_core.OWNER_COLUMN_UPDATES`. It drops the table-level UPDATE the first `migrate_core` (#1551) granted,
   which #1611 stopped granting but never revoked, so a database provisioned before #1611 no longer lets the control
   plane rewrite `approved_at` / `approved_resources`, move a binding to another owner or provider, or rewrite a
   link's `owner_id`, `account_id` or `source_kind`. Table-level `SELECT, INSERT` stay (current code grants them).
   On MySQL 8.4 the table-level revoke also silently drops the column UPDATE grants (no warning), on a newer
   database too; only the following GRANT restores them. Apply the tables text as one script that stops on the first
   error; if anything fails, re-run the whole text. Between REVOKE and GRANT the control plane gets 1142/1143, and if
   the GRANT is never applied, consent revocation, disconnect, link close and the mapping `lock_owner` read break. On
   a newer database the end state equals the start state. Verify with
   `SHOW GRANTS FOR 'pdp_owner_control'`: each line for those three tables contains no table-level UPDATE (only
   `UPDATE (<columns>)`).
12. `migrate_consent_revocation_final` (#1677, after `migrate_core`; step and row numbers may need renumbering at
   merge): `--emit-grants=roles` (owner) **before** `--apply` as `pdp_migrator`; no phase-2 text. Phase 1 grants the
   migrator `SELECT (revoked_at)` on `consent_policies` (the column exists, so there is no 1143 window; applied after
   `--apply` instead, every UPDATE of `consent_policies`, consent revocation included, fails with 1143 for every
   account until it lands). The `BEFORE UPDATE` trigger `trg_consent_policies_revoked_bu` lets `revoked_at` go from
   NULL to a timestamp once; any later change (back to NULL or to another timestamp) is refused with `SIGNAL`, for
   every account including root, so `pdp_owner_control` can no longer undo a revocation and bring back the old
   consent's `approved_resources` (the publisher fence and the auto-publish gate read `revoked_at`). Updates that
   leave `revoked_at` unchanged are not affected; the control plane only revokes `WHERE revoked_at IS NULL` and
   never hits it. No trigger existed on the table before; re-run is a no-op.
13. `migrate_owner_control_binding_insert_revoke` (#1678, after `migrate_core`; independent of step 11, either
   order): `--emit-grants` (owner), then `--apply` as `pdp_migrator` (no DDL; records the version). Its role-phase
   text is one idempotent `REVOKE IF EXISTS INSERT ON openbb_portfolio.connector_bindings FROM 'pdp_owner_control'
   IGNORE UNKNOWN USER`: it drops the table-level INSERT every `migrate_core` before #1678 granted. No code inserts
   a binding as `pdp_owner_control` (the control plane, the mapping repository and the connector CLI only read
   bindings and update their state columns), and the grant let it add a binding for any owner or provider, guarded
   only by `trg_connector_bindings_bi`. On MySQL 8.4 a table-level `REVOKE INSERT` keeps the column
   `UPDATE (state, secret_ref, disconnected_at)` grants (verified live), so no re-grant follows. On a newer
   database it only warns. Verify with `SHOW GRANTS FOR 'pdp_owner_control'`: the `connector_bindings` line is
   `SELECT, UPDATE (...)` with no `INSERT` (a bare `UPDATE` there means step 11 is still due).

14. `migrate_erasure_repoint` (#1673, after `migrate_erasure_hardening`; runbook row 15): `--emit-grants=roles`
   (owner), `--apply` as `pdp_migrator`, `--emit-grants=tables` (owner), then deploy the eraser. See "Erasure
   re-point (#1673)".
15. `migrate_activity_lifecycle` (#1683, after `migrate_generation_intervals` and step 14; runbook row 16): `--emit-grants=roles` (owner), `--apply` as `pdp_migrator`, `--emit-grants=tables` (owner),
   deploy the activity publisher and the eraser **together** (old writers stopped; until phase 2 both fail closed),
   then `--backfill` (dry run, counts only) and `--backfill --apply` as `pdp_migrator`, then the `--emit-revokes` text
   (owner, required: closes the backfill for good, then revokes). See "Activity revision lifecycle (#1653)".
16. `migrate_connector_binding_creation` (#1710, G-7, after `migrate_connector_guards`; runbook row 17; step and
   row numbers may need renumbering at merge): `--emit-grants=roles` (owner) **before** `--apply` (it grants the
   trigger definer `SELECT (owner_id, provider, secret_ref, state)` on `connector_bindings`; `state` is new and the
   column exists, so there is no 1143 window; without it every binding insert fails with 1143), then `--apply` as
   `pdp_migrator`; no phase-2 grants. `--apply` refuses (exit 2, count only) while any owner already has two
   bindings for one provider (preflight `duplicate_owner_provider_bindings`); the owner resolves those first. It adds
   `UNIQUE KEY uq_connector_bindings_owner_provider (owner_id, provider)` (race-free; the migrator already holds
   ALTER and INDEX) and replaces `trg_connector_bindings_bi` with `trg_connector_bindings_bi_v2` (new first, then
   the old one dropped). The v2 trigger refuses, for every account including the admin, a new binding whose state
   is not `consent_required`, whose `secret_ref` does not match `^[A-Za-z0-9._-]{1,64}\z` (case-sensitive; `\z`
   because `$` also matches before a trailing newline), that is a second row for the owner and provider in any
   state, or whose ref a disconnect locked (#1630 rule, kept). Messages are fixed and carry no value. Updates are
   unaffected here (`trg_connector_bindings_bu` stays until step 18); no post-backfill revoke touches `connector_bindings`. Re-run is a
   no-op.
17. `migrate_erasure_lifecycle_guard` (#1703, #1704; after step 15; runbook row 18): `--emit-grants=roles` (owner),
   `--apply` as `pdp_migrator`, `--emit-grants=tables` (owner; includes the `REVOKE IF EXISTS DELETE` of
   `pdp_eraser` on the lifecycle table), then deploy the eraser. See "Erasure and lifecycle guard hardening (#1703,
   #1704)".
18. `migrate_connector_secret_ref_update` (#1726, G-7, after step 16; runbook row 19): no new grants;
   `--emit-grants=roles` only repeats the migrator's `SELECT (secret_ref, state)` on `connector_bindings`, then
   `--apply` as `pdp_migrator`. Before `--apply`, count the live bindings with an empty ref (counts only):
   `SELECT COUNT(*) FROM connector_bindings WHERE (secret_ref = '' OR secret_ref IS NULL) AND NOT (state <=>
   'disconnected');`. Such a row could not be disconnected afterwards (a disconnect writes `locked:<binding id>`,
   which the v2 trigger refuses), so repair it first (a valid `secret_ref` name, or disconnect it before this step);
   `--apply` refuses (exit 2, preflight `empty_secret_ref_not_disconnected`, count only) while the count is non-zero.
   It replaces `trg_connector_bindings_bu` with `trg_connector_bindings_bu_v2` (new first, then the
   old one dropped). The v2 trigger refuses, for every account including the admin, an UPDATE that changes
   `secret_ref` (byte comparison, null-safe `<=>`, so a case-only or ICU-folded change counts, and a NULL written
   under a non-strict `sql_mode` is refused rather than stored as `''`) to anything but a name matching
   `^[A-Za-z0-9._-]{1,64}\z` (case-sensitive) or exactly `locked:` plus the old value's first 64 characters (the
   disconnect lock), and keeps the #1630 rule (a locked ref cannot be reset to the ref it locked). An UPDATE that
   leaves `secret_ref` unchanged is not checked. Messages are fixed and carry no value. Known limit (from #1630,
   unchanged): the rule is one lock deep, so a ref locked twice by direct SQL (`locked:locked:X`) may be updated to
   `X`. Re-run is a no-op.
19. `migrate_erasure_era` (#1751, after step 15; runbook row 20): `--emit-grants=roles` (owner; it only ensures
   `pdp_reader` and `pdp_migrator` exist), `--apply` as `pdp_migrator` (it already holds the schema `ALTER`), then
   `--emit-grants=tables` (owner): `GRANT SELECT (erasure_era) ON openbb_portfolio.erasure_tombstones TO
   'pdp_reader'`, the only new privilege (the read API's pre-#1643 flag `p` reads the marker; the reader still never
   reads `erased_counts`). `pdp_eraser` needs nothing new: it holds table-level `SELECT, INSERT` on the tombstones
   and `SELECT` on `canonical_generation_intervals`, whose `generation_id` it counts for the erased generations
   before clearing them. Deploy the eraser and the read API together after the grant. The column is
   `ENUM('unproven','intervals') NOT NULL DEFAULT 'unproven'`, added with `ALGORITHM=INSTANT` (no table copy);
   existing tombstones stay `unproven` for good (fail-closed). It is write-once: `trg_erasure_tombstones_bu` refuses
   every UPDATE for every account. `--apply` redeclares both append-only tombstone triggers, so it refuses an
   undeclared trigger on the table (#1727, #1754) and verifies their stored definition, definer and `sql_mode`
   before the ALTER. No UPDATE, no `GRANT OPTION`, no `*.*`. Re-run is a no-op.
20. `migrate_sweep_classification` (#1634, after `migrate_facts`; runbook row 21): `--emit-grants=roles` (owner; it
   only ensures `pdp_owner_control` and `pdp_reader` exist), `--apply` as `pdp_migrator`, `--emit-grants=tables`
   (owner). See "Sweep classification (#1634)".
21. `migrate_hold_release` (#1626 option b, owner decision 2026-12-18; after steps 4 and 5; runbook row 22):
   `--emit-grants=roles` (owner) **before** `--apply`: `GRANT SELECT (owner_id, candidate_ref, decided_by, outcome,
   owner_review_sha256) ON openbb_portfolio.reconciliation_decisions TO 'pdp_migrator'` (the trigger definer reads
   them; the columns exist, so there is no 1143 window). Then `--apply` as `pdp_migrator`: it appends `released` to
   the `outcome` ENUM (`ALGORITHM=INSTANT`, metadata only, no table copy) and adds
   `trg_reconciliation_decisions_release_bi`, which refuses a `released` row unless it is an owner row with an
   `owner_review_sha256` and the owner has more holds than releases on the same ref with the same hash. No runtime
   role gets a new privilege (`pdp_owner_reviewer`'s column INSERT already names `outcome`); `auto_policy` can never
   write a release. Decisions stay append-only (steps 4 and 5 unchanged). Deploy the release-aware code after
   `--apply`; a release written before it fails closed (the ENUM refuses the value, nothing is written). Re-run is a
   no-op. Both trigger counts are `FOR SHARE` locking reads, so racing releases serialize. Owner decision
   2026-12-18: a release clears the hold; once every owner hold on a ref is released the ref is unblocked, an
   unreleased hold of any hash blocks every candidate of the ref, and each candidate still needs an owner approval
   bound to its own hash.
22. `migrate_activity_supersession` (#1607, after step 17; runbook row 23): `--emit-grants=roles` (owner; it only
   ensures `pdp_publisher`, `pdp_eraser`, `pdp_reader` and `pdp_migrator` exist), `--apply` as `pdp_migrator`,
   `--emit-grants=tables` (owner), THEN deploy the activity publisher and the eraser. It creates `activity_supersessions` and replaces
   `trg_activity_revision_lifecycles_bi` with `trg_activity_revision_lifecycles_bi_v2` (new first, then the old one
   dropped). The publisher's lineage lookup reads the new table on every activity publish (plain creations included),
   so a publisher deployed before this step fails every activity publish closed (1146/1142, nothing written); the
   eraser counts the links in every erasure and rolls back the same way. See "Activity supersession (#1607)". Re-run is a no-op.
23. `pdp_legacy_publisher` (#1625, after `migrate_publication` and step 8 `migrate_generation_intervals` with its
   backfill and `--emit-revokes`): no DDL and no migration version. The owner
   applies the text of `python -m portfolio_utils.portfolio_db.publish.legacy_generations --emit-grants` (role row
   above), creates a dedicated user with `pdp_legacy_publisher` as its only, default role, and sets
   `PDP_LEGACY_PUBLISHER_DB_*` for it. Then, after each committed legacy import, run the step (dry run, counts only),
   then `--apply` (or the importer's `--apply --publish-generations`). Before the grants it fails closed (1142/1143,
   nothing written). Verify with `SHOW GRANTS FOR 'pdp_legacy_publisher'`: no DELETE, no table-level UPDATE, no `*.*`.

Trigger prerequisites (verified on MySQL 8.4 by the live smoke test, #1550):

- With binary logging on (the 8.4 default) a definer without SUPER cannot create triggers (error 1419). Before
  step 2 the owner either sets `log_bin_trust_function_creators = 1` or applies as an account allowed to create
  triggers. **Confirm at G2.** This applies to the FS-010 mirror triggers too.
- Triggers run with their definer's privileges, including SELECT on every column a body reads (`OLD.`/`NEW.`
  too). Without the phase-2 migrator column grants above, every insert into a guarded table fails with error
  1142/1143, for every writer including root. The canonical immutability triggers read no column and need none.
  The FS-010 mirror grants cover the insert and batch-commit path (identifiers, batch state, the rebuild hash; no
  amount, price, quantity or payload column). The live smoke test applies the mirror as a `pdp_migrator`-only
  user, then the sync writer inserts a batch and its children and commits it, and a post-commit change is still
  refused by the trigger.
- Not covered by those grants: the BEFORE UPDATE evidence-compare triggers of the observed mirror tables
  (`source_transactions`, `source_order_observations`, `source_instruments`, `source_accounts`, ...) and of
  `source_payloads` read every evidence column, including amounts, prices and payload columns. Applied as
  `pdp_migrator`, a `last_observed_at` move or a payload erasure fails with 1143 (verified on 8.4). Options: grant
  the migrator SELECT on those columns (it can be locked, see below), or apply FS-010 as an owner account that may
  hold them. **Decide at G2.**
- The triggers are owned by the migrator **user** that applied the DDL (their `DEFINER`), not by the role. That
  account must be kept (it may be locked with `ACCOUNT LOCK`; triggers still run) and must keep `pdp_migrator` as
  its default role. If the user is dropped, or loses the role or its default role, every insert into a guarded
  table fails.

Bare `--emit-grants` prints both phases under `-- phase 1/2` and `-- phase 2/2` headers in that order. The migrator
connects with `PDP_PORTFOLIO_DB_HOST/PORT/USER/PASSWORD` only.

### Account mapping (#1611)

`migrate_mapping` (after `migrate_publication`; same three steps) persists the FS-016 mapping engine. It **reuses
`pdp_owner_control`** rather than adding a role: the mapping review and its decisions run in the import-wizard
control-plane process, which already holds that role for links, decisions and epochs (one user per process). The
same `PDP_PORTFOLIO_DB_USER/PASSWORD` account therefore serves the control plane and the mapping repository, and the
panel's two `record_mapping_change` epoch bumps around each decision (#1566) run on it too.

- Tables reused: `accounts` (`include_new` inserts), `account_source_links` (link state; closed, never deleted;
  new guarded column `link_seq` for history order), `reconciliation_decisions` (one row per decision,
  `discrepancy_class = 'account_mapping'`, `decided_by = 'owner'`, `policy_epoch` = the owner's epoch at decision
  time; links keep their existing `decision_id` FK to it), `policy_epochs` (read).
- Tables added, all with `owner_id` and owner-scoped `(owner_id, id)` foreign keys: `account_discoveries`
  (masked; the institution reference only as its HMAC-SHA-256 digest), `account_discovery_rejections`,
  `account_mapping_profiles` (account type, opening date), `account_review_items`, `account_mapping_decisions`
  (action, target, review item, evidence; a `BEFORE UPDATE` trigger refuses every update).
- Phase 2 grants to `pdp_owner_control`: `INSERT` on `accounts`; `SELECT, INSERT` on the five new tables; column
  `UPDATE` only on the discovery refresh columns and on `account_review_items (status, resolved_by_decision_id)`.
  A `BEFORE UPDATE` trigger lets a review item move only from `open` to `resolved`, once, with a decision (the
  migrator gets column `SELECT (status, resolved_by_decision_id)` for it), and a generated `open_marker` with a
  unique key allows one open item per (owner, source key). No `DELETE`, no `UPDATE` on decisions, no `LOCK
  TABLES`, no schema-wide grant. `pdp_reader`, `pdp_sync_writer`, `pdp_publisher` and the AI service get nothing
  on the new tables.
- Serialization: every decision and discovery pass first runs `SELECT id FROM connector_bindings WHERE
  owner_id = ? FOR UPDATE` (`READ COMMITTED`) and validates under that lock. Bindings exist before any discovery
  (foreign key), so concurrent first passes and concurrent decisions on one account or on joint twins apply one
  after the other. A column `UPDATE` grant is enough for MySQL 8's locking-read check (verified on 8.4 by
  `test_mapping_repo_live.py`, which runs the shared repository contract and the control plane as a user holding
  only `pdp_owner_control` with only the emitted grants).

### Control-plane column grants (#1558, fixed with #1611)

`SELECT ... FOR UPDATE` needs `SELECT` plus `UPDATE`, `DELETE` or `LOCK TABLES` on MySQL 8 (`FOR SHARE` needs only
`SELECT`). `commit_change` locks `policy_epochs`, where the role had only `SELECT, INSERT`, so every epoch bump
failed with error 1142. `migrate_core` now grants `UPDATE (changed_at)` on `policy_epochs` and adds
`trg_policy_epochs_bu`, which refuses every update, so epochs stay append-only (`LOCK TABLES` is schema-wide and
was rejected: it would let the role write-lock facts and generations). The role's table-level `UPDATE` is narrowed
to the columns the code changes: `consent_policies (revoked_at)`, `connector_bindings (state)`,
`account_source_links (effective_to, link_state, active_marker)`; `reconciliation_decisions` is `SELECT, INSERT`.
Still table-level `UPDATE` (no caller yet, left for the owner workflows they were granted for):
`account_classifications`, `account_annotations`, `portfolios`, `portfolio_account_assignments`,
`portfolio_groupings`, `source_precedence`, `approval_policies`.
- Production wiring: `mapping_mysql.mapping_engine_from_env()` returns the MySQL-backed engine when
  `PDP_PORTFOLIO_DB_USER` and `PDP_PORTFOLIO_DB_PASSWORD` are set (optional `PDP_MAPPING_HOUSEHOLD_ID`, a UUID, for
  `include_new`), and `None` otherwise, so the review stays fail-closed (503).

### Operator connector CLI (#1646)

`python -m portfolio_utils.portfolio_db.connector_cli status|pause|resume|disconnect --owner <uuid> --provider
snaptrade [--reason-file F] [--confirm disconnect] [--apply]` closes runbook gap G-3: rollback step 1 without the
import wizard. It calls the same `ConnectorControl.pause` / `resume` / `disconnect` as the routes over
`MySqlControlRepository`, so the state checks, the epoch bump, the lifecycle event and the publish and worker
fences are the routes'. Without `--apply` the method runs over a read-through repository that captures the change
and writes nothing. Reconnect is not offered: it needs a new secret-store reference and the owner's consent review,
so it stays a wizard route.

- **Credentials.** `PDP_PORTFOLIO_DB_*` (a user holding only `pdp_owner_control`), TLS required as for every
  `default_connect` user (`db_tls`, #1610). No new role, no new grant. Nothing is printed but states, epochs and
  refusal codes; database errors print the class name and errno only.
- **Owner binding.** `--owner` must be a UUID and equal `IMPORT_WIZARD_OWNER_ID`, the single owner the wizard binds
  its sessions to (D1). An unset or different value is refused before any connection (`owner_unconfigured`,
  `owner_mismatch`), and `ConnectorControl` refuses a binding of another owner.
- **Residual trust (accepted).** The CLI has no owner session, no CSRF token and no bearer token. Whoever runs it on
  the host with the `pdp_owner_control` credentials already holds owner authority over the control plane: the same
  credentials allow the same changes by direct SQL (within the column grants and the #1630 triggers). The CLI adds
  no capability beyond them. It only adds the state checks, the dry run and an audit trail. Host access to
  `PDP_PORTFOLIO_DB_*` must therefore be limited to the owner (the same rule as for the wizard process). The owner-id
  check guards against operator mistakes; it is not an authentication factor.
- **Audit.** Lifecycle rows written by the CLI carry `actor = 'owner'`, `channel = 'operator_cli'` and, with
  `--reason-file` (required for `disconnect --apply`), `reason_sha256` (SHA-256 of the reason text after CRLF to
  LF, Unicode NFC and stripping, at most 500 characters). It does not store or print the reason text, but an
  unsalted hash can confirm a guessed reason; the operator keeps the file. Wizard routes
  write `channel` NULL, so they work whether or not `migrate_lifecycle_channel` is applied; NULL with
  `actor = 'owner'` means an owner-session route. Without the migration the CLI's `--apply` fails with 1054 and the
  whole change rolls back (no epoch row, no state change).
- **No MCP or HTTP surface.** It is a CLI only: no route is added, no import-wizard or MCP module imports it.
- Tests: `tests/portfolio_db/test_connector_cli_1646.py` (offline); `test_connector_cli_live.py` (live, a user
  holding only `pdp_owner_control`, publisher as `pdp_publisher`, throwaway MySQL 8.4).

### Binding creation (#1682)

No package code creates a `connector_bindings` row. `migrate_owner_control_binding_insert_revoke` (#1678) removed the
unused table-level INSERT from `pdp_owner_control`, and `test_no_package_code_inserts_a_binding` allows exactly one
writer: `portfolio_db/demo_seed.py` (admin, synthetic `_demo` database only, #1686). A real binding is therefore
created by an **owner-run operator step**, not by a role: runbook section 2, "Create the connector binding (#1682)".

**Decision: operator step, no standing INSERT grant.** Options weighed:

| Option | For | Against |
|---|---|---|
| A. Operator step: the owner runs one guarded `INSERT` as the admin account that already applies the `--emit-grants` text (**chosen**) | No new role or credential; nothing in a long-running process can create a binding; it happens once per owner and provider (D1: one owner, one provider), and every later credential change goes through reconnect, which already exists | Manual; correctness depends on the runbook's precondition checks (owner, no existing row, no tombstone, ref naming) rather than on code; known audit gap: no `connector_lifecycle_events` row records the creation (the event ENUM has none); only `created_at` does |
| B. Narrow role (`pdp_binding_creator`: column `INSERT (id, owner_id, provider, secret_ref, state)` plus the SELECTs its checks need) behind a wizard connect route | Checks live in code and tests; audit through the route | Brings back a standing binding INSERT in the wizard process, which #1678 just removed; a compromised wizard could add a binding; needs a connect flow that does not exist yet |

Threat analysis (what a wrongly created binding could do, and what stops it):

- **T1, second binding shadows the first (kill-switch bypass).** The control plane and the worker gate
  (`MySqlControlRepository.binding` / `gate_snapshot`) read `WHERE owner_id = ? AND provider = ? ORDER BY id LIMIT 1`.
  The unique key is `(owner_id, provider, secret_ref)`, so a second row with another ref is accepted by the schema;
  if its id sorts first it replaces a `paused`, `disconnected` or `mapping_required` binding as the one the wizard,
  the CLI and the worker act on, and pause, disconnect and continuity review are bypassed for fetching (the
  snapshot publisher reads every row's state, so publication stays fenced). **Guard:** the step refuses when any row exists for the owner and provider, in any state
  (locking read + `NOT EXISTS` in the same transaction). A replacement credential is always a reconnect (new
  `secret_ref` on the existing row, #1579), never a new row. Defence in depth needs a trigger (follow-up below).
- **T2, binding after erasure.** Tombstones are per binding id; a new row has a new id, so the worker's
  `connector_erased` check would not match it (the publishers still refuse every binding of the provider once any
  tombstone exists, and `credential_erased` still matches a reused name). **Guard:** the step refuses when `erasure_tombstones` has any row for the owner and provider, and the
  operator checks the ledger fence (`erasure_ledger --owner <uuid>` prints `"fence": "open"` in its JSON status line) first. Reconnecting after an erasure
  stays the open owner decision under "Erasure (#1580)".
- **T3, reuse of a locked or erased credential name.** `trg_connector_bindings_bi` (#1630) refuses a ref that a
  disconnect locked for the same owner and provider (needs the migrator's phase-2 column SELECT from
  `migrate_connector_guards`, or every insert fails 1143). The step also requires a ref that matches the control
  plane's pattern, written `^[A-Za-z0-9._-]{1,64}\z` in the SQL (MySQL's `$` also matches before a trailing
  newline, so `$` would admit `name\n`; `_SECRET_REF_RE` in `connector_control.py` uses `$` and Python's `re.match`
  has the same trailing-newline behaviour, pre-existing and not changed here), so it never starts with `locked:`, and equals the worker's
  `SNAPTRADE_WORKER_CREDENTIAL_REF` (the worker refuses any other ref, `credential_erased` covers erased names).
- **T4, skipping consent.** The row is created in state `consent_required`, never `ready`: the owner's consent
  approval in the wizard is what moves it to `ready` (`ConnectorControl.approve_consent`), and the worker and publisher
  gates also refuse without active consent. `unconfigured` is not used: approval only promotes `consent_required`.
- **T5, wrong owner.** `owner_id` must equal `IMPORT_WIZARD_OWNER_ID` (the same rule as the connector CLI, #1646) and
  exist in `owners` (FK). A binding of another owner would be invisible to the wizard and the CLI, which refuse
  other owners, but the worker would still read it.
- **T6, secrets in transit.** `secret_ref` is a secret-store **name**; the step never handles the key pair. The
  statement and its output contain the name and the owner UUID only; keep them out of tickets and shell history like
  the other placeholders.

**Grants.** None. The admin account needs `SELECT, INSERT` on `openbb_portfolio.connector_bindings` and `SELECT` on
`owners` and `erasure_tombstones` (any account that applies the `--emit-grants` text already has them). No role
gains anything; `pdp_owner_control` keeps `SELECT` and `UPDATE (state, secret_ref, disconnected_at)` on bindings.

**Fit with the connector CLI (#1646).** Creation is not a `connector_cli` subcommand: the CLI runs as
`pdp_owner_control`, which has no INSERT, and adding one would undo #1678. The step reuses the CLI's owner rule
(`--owner` = `IMPORT_WIZARD_OWNER_ID`) and ends with `connector_cli status --owner <uuid>`, which must answer
`connection_state` `consent_required` (proof that the wizard and the CLI see the new row). After that, every change
goes through the existing paths: consent approval and reconnect (wizard), pause, resume, disconnect (wizard or CLI).

**OWNER DECISION (1): keep the operator step, or add an in-app creation path later.** Recommended default: keep the
operator step for D1 (one owner). Revisit only when the wizard connect flow is built; then prefer a short-lived
credential (like `PDP_ERASER_DB_*`, set only during an onboarding window) for a dedicated role over a standing grant
in the wizard process.

**OWNER DECISION (2): DB-enforced one-binding rule.** Recommended default: yes, as a follow-up migration that extends
`trg_connector_bindings_bi` to refuse a second row for the same `(owner_id, provider)` and any state other than
`consent_required`, so T1 and T4 hold even for an admin who skips the runbook checks. The demo seeder already inserts
one `consent_required` row per owner, so it is compatible.

### Erasure (#1580)

Local erasure (PRD 15.5 item 4, FS-039) is the one place rows are deleted. `migrate_erasure` (openbb_portfolio) and
`migrate_mirror_erasure` (source mirror) are dry-run by default (`--apply` opt-in, owner, after a backup) and emit
their grants as text in two phases like the other migrations.

- **Dedicated role.** Every `DELETE` grant goes to `pdp_eraser` alone, table by table, never `GRANT OPTION`, `*.*`
  or a schema-wide grant. Its column SELECTs cover only the keys and filter columns its `WHERE` clauses read (no
  amounts, units, labels beyond `masked_label`, ciphertext or secret refs). Unit test:
  `tests/portfolio_db/test_erasure_migrations.py`; live test (restricted users, throwaway MySQL):
  `tests/portfolio_db/test_erasure_live.py`.
- **Never deletable:** `accounts`, `account_source_links`, `ingest_receipts` (kept, status `erased`, counts only),
  `connector_bindings`, `connector_lifecycle_events`, `erasure_tombstones`, `source_payloads` (crypto-shredded in
  place: `ciphertext` emptied, `erased_at` set), `source_instruments`, and all CSV, manual and Bank of America rows
  (scope is `source_kind = 'snaptrade'` for canonical rows and the binding for mirror rows).
- **Mirror delete triggers.** The append-only `BEFORE DELETE` triggers are replaced (`DROP TRIGGER` + `CREATE
  TRIGGER`, same names) by versions that still refuse unless the row's binding has a `source_erasures` row. Batches
  keep the committed-batch rule for everyone else. New `BEFORE INSERT` guards refuse rows for an erased binding.
  Between the drop and the create the table has no delete trigger; no role but `pdp_eraser` holds `DELETE`.
- **Definer grants (owner G2 item).** The new mirror triggers run as `pdp_migrator`, so phase 2 grants it column
  SELECT on `source_erasures (binding_id)` and the binding/batch/run keys, plus full SELECT on `source_payloads`
  (the existing payload-erasure `BEFORE UPDATE` trigger compares every column). The migrator account is
  owner-operated and used only for applies (not locked by default, #1703; see "Trigger prerequisites")
  and ciphertext is encrypted; narrow at G2 if preferred.
- **Fence reads.** `pdp_publisher`, `pdp_sync_writer` and `pdp_owner_control` get column SELECT on
  `erasure_tombstones` (ids, owner, provider, binding, digests, time), never `erased_counts`.
- **Process and credentials.** `PDP_ERASER_DB_*` is set only in the import-wizard process, ideally only during an
  erasure window; without it the erasure routes answer 503. No agent, MCP profile or maintenance task can call the
  routes (`deny-snaptrade-connector-panel` in `capability_policy.json`).
- **Out-of-band ledger.** `PDP_ERASURE_LEDGER` (absolute path, outside the database and its backups, created once)
  holds a hash-chained copy of every tombstone. The worker and both publishers refuse SnapTrade work when the
  ledger is missing, corrupt or unconfigured, when it names a binding with no database tombstone (restore fence,
  matched by `(owner, binding_id)`, never by tombstone id), or when a tombstone matches the binding or its secret
  ref. A confirm for a binding the ledger already names is refused (`erasure_pending`); the operator finishes it
  with `python -m portfolio_utils.portfolio_db.erasure_ledger --owner <uuid> --reapply --apply` (dry run without
  `--apply`; `--create` makes the ledger once at deploy). Re-apply runs the erasure as `pdp_eraser` and re-locks a
  restored binding through `pdp_owner_control` (`PDP_PORTFOLIO_DB_*`).
- **Ledger threat model.** The hash chain detects edits, reordering and lines removed from the middle. A truncated
  tail, a rollback to an older copy (a prefix of the chain) and replacement by another valid ledger are detected by
  the tail anchor (#1637, below). Not detected: rolling back the database and the file to matching older states
  together. Someone holding both the `pdp_eraser` DB credentials and write access to the ledger file (the
  import-wizard process has both) could append forged lines and move the anchor forward; they cannot delete
  tombstones (no DELETE, `BEFORE DELETE` refuses) or roll the database back, so the restore fence still holds for
  every real tombstone. Mitigation for both is operational: owner-only directory outside the database and its backups
  (`/mnt/data2/openbb-erasure`, created `install -d -o 1000` before the first `docker compose up`, read-only for
  the worker), and an independent copy.
- **Secret-ref truncation.** Names are at most 64 characters by validation. A longer legacy name is cut to 64 when
  locked (`locked:<first 64>`), so its tombstone digest covers those 64 characters and `credential_erased` would
  not match the full name; `connector_erased` (by binding id) still applies.
- **Delete guards.** `migrate_erasure` adds a `BEFORE DELETE` trigger on every deletable table that refuses any row
  not provably SnapTrade-sourced (own `source_kind`, its snapshot's, or its generation's receipt or snapshot;
  activities, transfer links and privacy rows while a non-SnapTrade link remains; #1637 tightens these three, below).
  The eraser therefore cannot
  delete `csv_import`, `csv_legacy` or `manual` rows. The triggers run as `pdp_migrator`, which phase 2 grants
  column SELECT on what they read (`MIGRATOR_GUARD_COLUMNS`).
- **Owner decision (open).** Once a binding is erased, the publishers refuse that owner's SnapTrade data for every
  binding of the provider (the erased binding row stays), so the owner cannot connect SnapTrade again without a
  further change.

### Erasure hardening (#1637)

`migrate_erasure_hardening` (openbb_portfolio, after `portfolio_erasure`; dry run by default, `--apply` opt-in,
owner, after a backup; two-phase grant text like the others). **Order:** phase 1, `--apply`, phase 2, and only then
deploy the code that reads the anchor; code deployed before the table and grants exist fails closed at every fence
(1146/1142) and erasure refuses. Do not run an erasure between `--apply` and the code deploy: the old code does not
mark activities, so the v2 `activities` guard refuses its deletes; the erasure rolls back and reports `incomplete`
(ledger line written, fence closed), and `erasure_ledger --reapply --apply` finishes it after the deploy. `--apply`
without the phase-2 (table) grants makes the guarded deletes fail closed too (`pdp_eraser` cannot lock the anchor or
insert a mark, 1142; the `activities` guard's definer cannot read the marks), so every erasure rolls back until
phase 2 is applied.

- **SnapTrade link required.** The `portfolio_erasure` guards on `activities`, `transfer_links` and
  `privacy_classifications` (subject `activities`) only refused while a non-SnapTrade link remained, so an activity
  with no source link was deletable by `pdp_eraser`. New guards `trg_<table>_erase_bd_v2` require a SnapTrade link
  **and** no other link. Because activities are deleted after their links (FKs), the eraser first inserts each one
  into `erasure_activity_marks`; a `BEFORE INSERT` trigger accepts a mark only while the activity has a SnapTrade
  link and no other link, and the `activities` guard requires the mark. Marks go with their activity
  (`ON DELETE CASCADE`, so no DELETE grant); `BEFORE UPDATE` refuses. The v2 guards are created before the old
  ones are dropped (`DROP TRIGGER IF EXISTS`), so there is no unguarded moment.
- **Ledger tail anchor.** `erasure_ledger_anchors` (one row per owner: `entry_count`, `tail_sha256`,
  `anchored_at`) is read `FOR UPDATE` and moved to the ledger's tail in the erasure transaction, next to the
  tombstone row. The worker gate, both publishers, the erasure preview/confirm and the re-apply CLI require the
  ledger file to extend the owner's anchor: fewer entries is `ledger_truncated` (truncation, rollback to an older
  copy, a fresh empty file), a different chain hash at the anchored position is `ledger_replaced`. A `BEFORE UPDATE`
  trigger lets the anchor only move forward; `BEFORE DELETE` refuses. A database restored from an older backup
  carries an older anchor, which the current file still extends, so the restore fence and re-apply work as before.
  The eraser re-reads the ledger after taking the anchor `FOR UPDATE`, so two erasures for one owner (wizard and
  re-apply) each compare against, and anchor, the current file. An owner's first anchor is an INSERT: two first
  erasures racing on it make one fail on the unique key (fail closed, `incomplete`; `--reapply` recovers it).
- **Replay is fenced (#1637).** Both publishers run the erasure fence (including the anchor) right after the chain
  lock and before the replay lookup, in the same transaction, so a retry of a candidate committed before an
  erasure, a restore or a ledger tamper is refused (`connector_erased`, `restore_fence_closed`, `ledger_*`) instead
  of reported as `already_published`. The duplicate-key replay path runs it as well. CSV and manual replays are
  unchanged.
- **Anchor backfill.** Owners erased before #1637 have no anchor, so nothing is checked for them until their next
  erasure. `python -m portfolio_utils.portfolio_db.erasure_ledger --owner <uuid> --anchor` (dry run; `--apply`
  writes, as `pdp_eraser`) verifies the chain, refuses `ledger_incomplete` when a DB tombstone of the owner is not in
  the file, and inserts the anchor for the current tail only when the owner has none. It never moves an existing
  anchor (and the `BEFORE UPDATE` trigger refuses a backwards move).
- **Grants.** `pdp_eraser`: INSERT and column SELECT on the marks; INSERT, column SELECT and column UPDATE
  `(entry_count, tail_sha256, anchored_at)` on the anchors (`SELECT ... FOR UPDATE` needs SELECT plus an UPDATE
  grant; no `LOCK TABLES`). `pdp_publisher`, `pdp_sync_writer`, `pdp_owner_control`: column SELECT
  `(owner_id, entry_count, tail_sha256)` on the anchors. `pdp_migrator` (definer): column SELECT on what the
  triggers read (`MIGRATOR_GUARD_COLUMNS` in `migrate_erasure_hardening`). No DELETE, no `GRANT OPTION`, no `*.*`.
- Tests: `tests/portfolio_db/test_erasure_hardening_1637.py` (offline), `test_erasure_live.py` (live, restricted
  users, throwaway MySQL 8.4).

FS-010/011/012 ship the full grant script as a dry-run module (prints SQL; `--apply` opt-in) with a test that
parses it and asserts: no `DELETE` (except the `pdp_eraser` grants of #1580 above), no `GRANT OPTION`, no `*.*`, no grant naming `openbb_fmp_cache_test` except
the SELECT lines above, and no grant at all to the FMP/AI/widget principals.

### Erasure re-point (#1673)

`activity_revisions.supersedes_revision_id` is an owner-scoped FK with no `ON DELETE` clause (RESTRICT). When erasure
deleted a SnapTrade-only revision of a shared activity that a kept revision superseded, the whole erasure failed with
1451. Owner decision (2026-12-17): the eraser re-points the kept link to the nearest surviving predecessor (NULL when
none survives) and records it; erasure always succeeds for this case. `migrate_erasure_repoint` (openbb_portfolio,
after `portfolio_erasure_hardening`; dry run by default, `--apply` opt-in, owner, after a backup; two-phase grant text).

- **Mechanism: a narrow trigger exception, not a new FK action.** `trg_activity_revisions_bu` (`migrate_facts`,
  refuses every UPDATE) is replaced by `trg_activity_revisions_bu_v2` (created first, then the old one dropped with
  `DROP TRIGGER IF EXISTS`, so the table is never unguarded). It still refuses every UPDATE, for every account
  including the administrator, except one that changes `supersedes_revision_id` alone (every other column compared
  NULL-safe) from exactly the `from_revision_id` to exactly the `to_revision_id` of a matching
  `erasure_revision_repoints` row. Such a row exists only once its own INSERT made that exact change (below), after
  which no link equals its `from_revision_id`, so in practice the only UPDATE that passes is the one the ledger
  trigger makes. `ON DELETE SET NULL` was not used: it cannot pick the nearest survivor, it fires no trigger (no audit
  row) and changing the FK copies the table.
- **Re-point and delete in one statement (security follow-up).** The first version let `pdp_eraser` insert a ledger
  row and then UPDATE the link itself. With no erasure running, a row with a made-up tombstone id for a kept revision
  re-pointing `a2 -> a1` was accepted, then the UPDATE: `a2` survived and the kept revision skipped it. MySQL has no
  deferred checks, so "`from` is deleted in the same transaction" cannot be checked at commit, and any in-flight
  marker (a `source_erasures` row, a per-connection table as in #1643) is one `pdp_eraser` itself could write.
  Instead an `AFTER INSERT` trigger on `erasure_revision_repoints` (definer `pdp_migrator`) does the re-point
  (compare-and-set on `from_revision_id`) and then deletes every revision the walk skipped, `from_revision_id` first;
  if any step fails the INSERT fails as a whole. `pdp_eraser` has no UPDATE on `activity_revisions`. So a link can
  only move off a revision in the statement that deletes it; what a `pdp_eraser` session can still do outside an
  erasure is delete SnapTrade-derived revisions, which the #1580 delete guards already allowed it. The tombstone id
  in the row is the eraser's record, not a check.
- **Ledger record.** `erasure_revision_repoints` (owner, tombstone id, activity id, kept revision, erased
  `from_revision_id`, new `to_revision_id` or NULL, time): ids only, never amounts, content hashes or descriptions; no
  FK to revisions or activities, so it outlives them and never blocks a later erasure. `BEFORE UPDATE` and `BEFORE
  DELETE` refuse (append-only). A `BEFORE INSERT` trigger accepts a row only when the kept revision currently
  supersedes `from_revision_id` (same owner and activity), the walk up the chain from `from_revision_id` reaches
  `to_revision_id` (or the root) within `MAX_DEPTH` (999) steps through SnapTrade-derived revisions only, and no
  revision on the walk still has an `activity_source_links` row (refused with 1644, not 1451). The walk runs at most
  `MAX_DEPTH + 1` recursion iterations, within `cte_max_recursion_depth` (1000), so a longer chain gets the SIGNAL
  rather than error 3636. The eraser inserts the row after deleting the SnapTrade source links and just before the
  `activity_revisions` delete, in the erasure transaction (atomic with the deletes and the tombstone row); the tombstone's
  `erased_counts` and the preview (hashed into `preview_sha256`, which the file ledger line carries) include
  `activity_revisions_repointed`. The out-of-band ledger file keeps its tombstone-only line format: it is written
  before the transaction, so it cannot know the re-points, and a new line kind would make deployed readers fail
  closed (`ledger_corrupt`).
- **Hashes.** `content_sha256` never covered `supersedes_revision_id` (it is the revision's own content), so a
  re-pointed revision keeps its hash and the #1649 rebuild verifier, which does not read the link, still matches.
- **Delete order.** Erased revisions are deleted newest `revision_no` first (`DELETE ... ORDER BY revision_no DESC`):
  InnoDB checks the FK row by row, so one multi-row DELETE of a correction chain (both revisions erased) failed with
  1451 whenever the older revision's id sorted first. This relies on a superseding revision always having a higher
  `revision_no` than the one it supersedes (`publish.activities` appends `n+1`). A future writer that links revisions
  across sources, or otherwise sets `supersedes_revision_id`, must keep that, or erasure of a chain fails closed (1451,
  `incomplete`). A branched chain (two revisions superseding one) also fails closed: the first re-point deletes the
  shared predecessor while the other still references it.
- **Grants.** `pdp_eraser`: column `SELECT (supersedes_revision_id, revision_no)` on `activity_revisions` (keys only,
  no amounts; no UPDATE); `INSERT` on `erasure_revision_repoints` (no SELECT, UPDATE or DELETE). `pdp_migrator`
  (definer): column SELECT on every `activity_revisions` column (the v2 trigger compares OLD and NEW of each; the
  migrator account is owner-operated, not locked: the owner runs `--apply` as it and uses it for nothing else,
  #1703), on the re-point columns, on
  `activity_source_links (owner_id, revision_id)` and on the generation/receipt/snapshot source columns the SnapTrade
  check reads (`MIGRATOR_GUARD_COLUMNS` in `migrate_erasure_repoint`); column `UPDATE (supersedes_revision_id)` and
  `DELETE` on `activity_revisions`, used only by the ledger's `AFTER INSERT` trigger (the #1580 delete guard still
  applies to its deletes). No `GRANT OPTION`, no `*.*`.
- **Order.** Phase 1, `--apply`, phase 2, then deploy the eraser code. That code reads `supersedes_revision_id` for
  every erasure that touches an activity revision, so deployed before phase 2 it fails closed (1143, `incomplete`;
  `erasure_ledger --reapply --apply` finishes it). Old code keeps working after `--apply`.
- Tests: `tests/portfolio_db/test_erasure_repoint_1673.py` (offline), `test_erasure_repoint_live_1673.py` (live,
  restricted users, throwaway MySQL 8.4).

### Generation in-force intervals (#1643)

`migrate_generation_intervals` (openbb_portfolio, after `portfolio_pointer_rollback`; dry run by default, `--apply`
opt-in, owner, after a backup; two-phase grant text) adds `canonical_generation_intervals` (data-model 3.11,
"In-force history"). **Order (binding):** phase 1, `--apply`, phase 2, deploy the code that writes and reads the
intervals (every old writer stopped), `--backfill` (dry run prints counts only), `--backfill --apply` as the
migrator immediately after, then the post-backfill revoke below. Never backfill before the deploy: old code moving a
pointer after the backfill leaves the chain's last backfilled interval open over another generation's period, the new
code closes it late, and a closed interval is immutable. The backfill only writes before each chain's first existing
interval; a `BEFORE INSERT` trigger enforces it (a `backfill` row ends no later than the chain's earliest
`in_force_from`; any other row is open and starts no earlier than the chain's latest bound). The same trigger refuses
a `generation_id` that is not a generation of the row's own chain (same owner, account, resource and
`generation_no`; the FK checks the owner only), whoever opens the row.

**Who may write `backfill`.** A `backfill` row needs an open backfill session of the *calling* connection in
`generation_interval_backfill_sessions` (the backfill inserts `CONNECTION_ID()` at the start of each chain's
transaction and closes it before the commit, so no other connection ever sees it open; a `BEFORE UPDATE` trigger
lets a session close once and never reopen), and is refused outright once `generation_interval_backfill_closed`
holds its one row (`id = 1`; its triggers refuse UPDATE and DELETE). Only `pdp_migrator` may open a session; no role
may write the flag (the owner sets it in the post-backfill step). Not `USER()`/`CURRENT_USER()`: a trigger runs as
its definer, so `CURRENT_USER()` and the active roles are the definer's, and `USER()` is a deployment-specific login
the DDL cannot know; `CONNECTION_ID()` is always the calling session's.

Until phase 2 is applied, the new code fails closed: publishes, rollbacks and erasures roll back (1142/1146). Phase 2 grants:

- `pdp_publisher`, `pdp_pointer_rollback`: SELECT, INSERT on the table; column UPDATE `(in_force_to)` (closing; the
  `FOR UPDATE` read of the open interval needs it).
- `pdp_eraser`: SELECT, INSERT; column UPDATE `(in_force_to, generation_id)` (clearing the id of an erased
  generation before its delete; the owner-scoped FK refuses the delete otherwise, and the `BEFORE UPDATE` trigger
  refuses clearing the id of a generation that is not SnapTrade-derived).
- `pdp_reader`: SELECT (the read API's as-of query).
- `pdp_migrator`: SELECT, INSERT on the table (trigger definer; the one-off backfill) and column SELECT on
  `canonical_generations (id, owner_id, account_id, resource, generation_no, published_at, superseded_at,
  effective_marker)`, `pointer_rollback_decisions (owner_id, account_id, resource, to_generation_id,
  to_generation_no, decided_at)` and `erasure_tombstones (owner_id, erased_at)` for the backfill; column SELECT
  `canonical_generations (id, owner_id, account_id, resource, generation_no)` for the trigger's chain check (kept
  after the revoke); SELECT on `generation_interval_backfill_closed`; SELECT, INSERT and column UPDATE `(closed_at)`
  on `generation_interval_backfill_sessions`.
- No writer role (`pdp_publisher`, `pdp_pointer_rollback`, `pdp_eraser`) and not `pdp_reader` gets any grant on
  the two backfill gate tables.

**Post-backfill step (required).** Once `--backfill --apply` has run, the owner applies the text of
`migrate_generation_intervals --emit-revokes`. It first sets the closed flag (from then on every `backfill` row is
refused, whoever writes it and whatever grants are re-applied; re-running the text is a no-op), then revokes:

```sql
INSERT IGNORE INTO openbb_portfolio.generation_interval_backfill_closed (id) VALUES (1);
REVOKE INSERT ON openbb_portfolio.canonical_generation_intervals FROM 'pdp_migrator';
REVOKE INSERT ON openbb_portfolio.generation_interval_backfill_sessions FROM 'pdp_migrator';
REVOKE UPDATE (closed_at) ON openbb_portfolio.generation_interval_backfill_sessions FROM 'pdp_migrator';
REVOKE SELECT (published_at, superseded_at, effective_marker) ON openbb_portfolio.canonical_generations FROM 'pdp_migrator';
REVOKE SELECT (owner_id, account_id, resource, to_generation_id, to_generation_no, decided_at) ON openbb_portfolio.pointer_rollback_decisions FROM 'pdp_migrator';
REVOKE SELECT (owner_id, erased_at) ON openbb_portfolio.erasure_tombstones FROM 'pdp_migrator';
```

It keeps SELECT on `canonical_generation_intervals` and both gate tables (the INSERT trigger reads them as its
definer), `canonical_generations (id, owner_id, account_id, resource, generation_no)` (the trigger's chain check,
`TRIGGER_COLUMNS`) and `canonical_generations (id, receipt_id, snapshot_id)` (the erasure guards'
`MIGRATOR_GUARD_COLUMNS`). Re-running this migration's phase-2 text re-grants the revoked privileges; revoke again
afterwards (the flag stays set regardless). A backfill after this step writes nothing: refused by the flag (1644) or,
once revoked, by the grants (1142). Applying it before the backfill closes the backfill for good, so run it only
after `--backfill --apply`.

Lock order: every writer of a chain locks its head generation (`ORDER BY generation_no DESC LIMIT 1 FOR UPDATE`)
before any interval row; erasure locks the head of every affected chain (sorted) before marking activities (the
mark's FK share-locks the activity) and before clearing interval ids, with
its existing column SELECT and column UPDATE on `canonical_generations` (no new grant, no LOCK TABLES).

No role gets DELETE, table-level UPDATE, LOCK TABLES, GRANT OPTION or `*.*`. Triggers refuse every DELETE and every
UPDATE except closing an open interval once and clearing `generation_id` of a SnapTrade-derived generation, for
every account including the administrator.

### Activity revision lifecycle (#1653)

`migrate_activity_lifecycle` (#1683, design I1 of `specs/gh-1653-activity-asof/design.md`, option B; openbb_portfolio,
after `portfolio_generation_intervals`; dry run by default, `--apply` opt-in, owner, after a backup; two-phase grant
text) adds the insert-only side table `activity_revision_lifecycles` (data-model 3.6): one row per published
activity revision, `active` or `cancelled`. `activity_revisions` and its immutability trigger are not changed. **Order
(binding):** phase 1, `--apply`, phase 2, deploy the publisher and the eraser together (every old writer stopped),
`--backfill` (dry run prints counts only), `--backfill --apply` as the migrator, then the post-backfill revoke below.
Until phase 2 the new publisher and eraser fail closed (1142/1146). The backfill covers every published revision
without a row, including those an old publisher wrote between `--apply` and the deploy.

**Who may record what.** The `BEFORE INSERT` trigger accepts a row only for a published revision (non-NULL
`generation_id` of an `activities` generation). A `publisher` row must also match what the publisher wrote in the
same transaction: `cancelled` needs `supersedes_revision_id`, the revision's generation is its chain's newest by
number, the revision is its activity's `effective_revision_id` (the row is written after the pointer
compare-and-set), and `cancelled` iff `activities.status = 'rejected'` (`active` iff `'effective'`). So INSERT alone
cannot record a lifecycle for an older revision or one that contradicts the status. A `backfill` row needs an open
session of the *calling* connection in `activity_lifecycle_backfill_sessions` (only `pdp_migrator` may insert one;
opened at the start of each account's transaction, closed before the commit; a `BEFORE UPDATE` trigger lets it close
once) and is refused once `activity_lifecycle_backfill_closed` holds its row (UPDATE and DELETE refused), the same
gate as "Generation in-force intervals". `BEFORE UPDATE` refuses every update; `BEFORE DELETE` accepts only a row
whose revision is SnapTrade-derived (erasure); since #1704 it refuses every direct delete and a row goes only by the
FK cascade of its revision's delete (see "Erasure and lifecycle guard hardening (#1703, #1704)").

**Backfill (hash-verified).** For each published revision without a row the migrator recomputes `content_sha256`
from the stored columns for every pinned publisher version (`PINNED_PUBLISHER_VERSIONS`; a unit test fails if the
current `PUBLISHER_VERSION` is missing) and both lifecycles, and records the lifecycle only if every match names one.
Otherwise the revision is `lifecycle_unprovable`: it stays unrecorded (a read that picks it answers
`history_unavailable`), the CLI prints the count (never values) and exits 1. A stored zero is also tried as `-0` (the
publisher hashes `Decimal('-0')` as `-0`, MySQL returns `0`). A `backfill` row needs no predecessor for `cancelled`:
#1673 erasure may re-point a kept revision's `supersedes_revision_id` to NULL, and the hash still proves it. Legacy
revisions (`generation_id` NULL) are never recorded.

Phase 2 grants:

- `pdp_publisher`: INSERT on `activity_revision_lifecycles`.
- `pdp_eraser`: column SELECT `(owner_id, revision_id)` and DELETE (the rows of the revisions it erases, deleted
  before them; the guard above refuses any other row). #1704 revokes the DELETE (step 17).
- `pdp_reader`: SELECT on the table; column SELECT `erasure_tombstones (owner_id, erased_at)` for the read API's
  pre-#1643 erasure flag (times only, never `erased_counts`).
- `pdp_migrator`: SELECT, INSERT on the table; SELECT on both gate tables, INSERT and column UPDATE `(closed_at)` on
  the sessions; column SELECT on what the INSERT trigger reads (`activity_revisions (id, owner_id, activity_id,
  generation_id, supersedes_revision_id)`, `activities (id, owner_id, effective_revision_id, status)`,
  `canonical_generations (id, owner_id, account_id, resource, generation_no)`; kept after the revoke) and, for the
  backfill only, on the hashed columns of `activity_revisions` (values, `valid_as_of`, type, amounts and states,
  currency, description, `content_sha256`) and the header of `activities`. The revision columns stay granted after
  the revoke: #1673's `trg_activity_revisions_bu_v2` reads every `activity_revisions` column as its definer.
- No writer role and not `pdp_reader` gets any grant on the gate tables. No table UPDATE, no other DELETE, no `*.*`.

**Post-backfill step (required).** Once `--backfill --apply` has run, the owner applies the text of
`migrate_activity_lifecycle --emit-revokes`: it first sets the closed flag (`INSERT IGNORE ... VALUES (1)`), then
`REVOKE IF EXISTS` the migrator's INSERT on the table, its INSERT and `UPDATE (closed_at)` on the sessions and the
backfill-only column SELECTs, keeping every column a trigger reads as its definer (this migration's, the erasure
guards', #1643's and #1673's re-point guard, `MIGRATOR_GUARD_COLUMNS` in `migrate_erasure_repoint`). Only the
`activities` header columns are revoked. Re-running the whole text is a no-op. Applying it before the backfill closes the backfill for
good.

### Erasure and lifecycle guard hardening (#1703, #1704)

`migrate_erasure_lifecycle_guard` (openbb_portfolio, after `portfolio_activity_lifecycle`; dry run by default, `--apply`
opt-in, owner, after a backup; two-phase grant text). Low-severity follow-ups of the #1673 and #1683 security reviews.

- **A re-point never skips an effective revision (#1703).** `trg_erasure_revision_repoints_bi_v2` keeps every check of
  `trg_erasure_revision_repoints_bi` and also refuses (1644) a ledger row whose walk skips a revision that any
  activity names as its `effective_revision_id`: the `AFTER INSERT` trigger would delete it and leave a dangling pointer
  (no FK on the pointer, by design). The eraser's plan already refused this case (`shared_activity_effective`). The v2
  guard is created first, then the v1 one dropped, so the ledger is never unguarded.
- **A lifecycle row goes only with its revision (#1704).** The #1683 delete guard only checked that the revision is
  SnapTrade-derived, so `pdp_eraser` could delete a lifecycle row and keep the revision (fails closed,
  `history_unavailable`). Now the lifecycle table's revision FK is `ON DELETE CASCADE`: one `ALTER TABLE` drops
  `fk_activity_revision_lifecycles_revision_id` and adds `fk_activity_revision_lifecycles_revision_cascade` (atomic DDL;
  MySQL refuses re-adding the dropped name in the same statement, 1826; guarded, so a re-run skips it). A revision
  delete (the eraser's, or the #1673 ledger trigger's; the #1580 guard still accepts only SnapTrade-derived revisions)
  removes its lifecycle row in the same row operation, and a revision delete that fails (1451 from
  `activity_source_links` or a successor's `supersedes_revision_id`) undoes its cascade, also under `DELETE IGNORE`,
  which only downgrades the 1451 to a warning (review F1: a trigger-based delete survived the skipped row).
  `trg_activity_revision_lifecycles_erase_bd_v2` (replacing `_erase_bd`, new first) refuses every direct delete
  (1644, any role; `IGNORE` never downgrades a `SIGNAL`); cascades fire no trigger. The cascade needs no privilege on
  the child table, so the eraser loses DELETE there; it keeps column SELECT `(owner_id, revision_id)` for the plan
  and the tombstone count (`activity_revision_lifecycles` in `erased_counts`: the rows it locks `FOR SHARE`, after the
  chain heads, just before the revision deletes, i.e. the rows the cascade removes).
- **Grants.** `pdp_migrator` (definer): column SELECT on what the re-point guard reads (`MIGRATOR_GUARD_COLUMNS` in
  `migrate_erasure_lifecycle_guard`, all already granted by steps 14 and 15 and kept by the #1683 post-backfill
  revokes); the lifecycle guard reads nothing. The FK swap needs only the migrator's schema-level `ALTER` and
  `REFERENCES` (no INSERT on the table, so it applies after the #1683 `--emit-revokes`). `pdp_eraser`: `REVOKE IF
  EXISTS DELETE ON openbb_portfolio.activity_revision_lifecycles ... IGNORE UNKNOWN USER` (its column SELECT stays).
  No `GRANT OPTION`, no `*.*`.
- **Migrator account (#1703).** It is not a locked account: the owner runs every `--apply` as it and uses it for
  nothing else. Its broad column SELECTs (every `activity_revisions` column, `source_payloads`) are acceptable because
  of that, not because it is locked. The owner may lock it between applies (`ACCOUNT LOCK`); triggers still run as
  their definer (see "Trigger prerequisites").
- **Order.** Phase 1, `--apply`, phase 2, then deploy the eraser. Between `--apply` and the deploy the old eraser's
  lifecycle delete is refused by the v2 guard; new eraser code before `--apply` fails on the RESTRICT lifecycle FK
  (1451). Each fails closed (`incomplete`); `erasure_ledger --reapply --apply` finishes the erasure after the deploy.
  Phase 2 only revokes; the new eraser does not need it.
- Tests: `tests/portfolio_db/test_erasure_lifecycle_guard_1703.py` (offline),
  `test_erasure_lifecycle_guard_live_1703.py` (live, restricted users, throwaway MySQL 8.4).

### Sweep classification (#1634)

`migrate_sweep_classification` (openbb_portfolio, after `portfolio_facts`; dry run by default, `--apply` opt-in, owner;
two-phase grant text; refuses `openbb_fmp_cache_test` and `openbb_fmp_cache` by name) adds the append-only table
`sweep_classifications`: the owner's statement that one instrument of one account is (`counted_in_cash='yes'`) or is
not (`'no'`) already inside that account's cash balance from `effective_from` (a market day) on; `'unresolved'`
withdraws an earlier classification. Granularity is per account **and** instrument, effective-dated (the G2 default
for #1624 item 4; the owner may amend). The newest `effective_from` on or before the holdings' market day wins, on the
same day the later `decided_at`; two newest rows that disagree resolve to nothing. Rows carry ids, the value, the date,
`decided_by='owner'`, `channel='owner_session'`, a SHA-256 over all of them and the decision time: no amount, label or
symbol. `BEFORE UPDATE` / `BEFORE DELETE` triggers refuse every change, for every account including the administrator.

- **Writer.** The import wizard's `POST /owner/sweep-classification` (bearer token + owner session + CSRF; deny-for-AI
  in `capability_policy.json`) runs `portfolio_db/sweep_classification.py` as `pdp_owner_control`
  (`PDP_PORTFOLIO_DB_*`). Phase 2: `SELECT` and a column-restricted `INSERT (id, owner_id, account_id, instrument_id,
  counted_in_cash, effective_from, decided_by, channel, decision_sha256, decided_at)` on the table; column `SELECT
  accounts (id, owner_id, lifecycle)` and `instruments (id, owner_id)` for its checks (unknown or excluded account,
  unknown instrument are refused). No table-level INSERT, no UPDATE or DELETE.
- **Readers.** `pdp_reader`: `SELECT` on the table. The PM canonical reader reads it, and the effective generations'
  `unresolved` rows (`position_snapshots` joined to `instruments`), in its one read-only snapshot; the advisor reader
  hands the same rows to the #1572 resolver. A classified `'yes'` is left out beside a cash balance (counted once), a
  `'no'` is a holding, and `sweep_unresolved` (resolver) / cash coverage `unresolved` (PM) clears only when no
  unclassified cash-equivalent row remains. A broker-reported `yes`/`no` is never overridden.
- **Before phase 2** the readers fail closed: an unreadable table or grant is no classification, so the blocker stays;
  the route answers 503 without settings and fails (1142) without the grant, writing nothing.
- No `GRANT OPTION`, no `LOCK TABLES`, no `*.*`.
- Tests: `tests/portfolio_db/test_migrate_sweep_classification.py`, `tests/import_wizard/test_sweep_classification_1634.py`
  (offline), `tests/portfolio_db/test_sweep_classification_live.py` (live, restricted users, throwaway MySQL 8.4).

### Activity supersession (#1607)

`migrate_activity_supersession` (openbb_portfolio, after `portfolio_erasure_lifecycle_guard`; dry run by default,
`--apply` opt-in, owner, after a backup; two-phase grant text; refuses `openbb_fmp_cache_test` and every other schema
but its own). Owner decision G2 (2026-12-18): a source correction that changes an activity's header (class, trade
date or time, settle date, instrument) **supersedes** the activity. Headers, the `(trade_date, id)` keyset and
`activity_revisions` stay immutable; no role gets UPDATE on a header column.

- **One publish transaction** (`publish/activities.py`): a NEW activity with the corrected header and its revision 1
  (same lineage key, `supersedes_revision_id` NULL), a publisher-written retiring revision on the OLD activity (its
  effective content, `lifecycle='cancelled'`), the old pointer moved there with status `superseded` (existing
  column UPDATE `activities (status, effective_revision_id)`), one `activity_supersessions` row (old, new, retiring
  revision, generation) and both lifecycle rows. The row must declare `header_change` (part of its `revision_ref`);
  an undeclared change is refused (`header_change_undeclared`), a declared one without a change too
  (`header_change_mismatch`). The approval must be an **owner** decision (`supersession_needs_owner`); the decision
  persister reports such a row `owner_pending` and never writes an automatic approval for it. The lineage lookup
  skips superseded activities, so a later correction lands on the live head.
- **`activity_supersessions`**: ids only. PK `(owner_id, old_activity_id)`, unique new activity and retiring revision
  (a linear chain). Owner-scoped FKs to `activities` (both sides), `activity_revisions` and `canonical_generations`,
  all `ON DELETE CASCADE`: the #1580 erasure removes the link with either side in the same row operation and needs
  no DELETE on this table; it locks (`FOR SHARE`) and counts the links just before the revision deletes and records
  the count (never the ids) as `activity_supersessions` in the tombstone's `erased_counts`. `BEFORE UPDATE` / `BEFORE DELETE` refuse every direct change (cascades fire no
  trigger). `BEFORE INSERT` admits a row only when the old activity is `superseded` with the retiring revision of
  this generation as its effective revision, and the new activity is `effective` on the same account with its
  revision 1 of the same generation as its effective revision.
- **Lifecycle guard v2.** `trg_activity_revision_lifecycles_bi_v2` keeps every #1683 check and also admits a
  `cancelled` publisher row on a `superseded` activity, only for the `retiring_revision_id` of its supersession row.
- **Reads.** The current read filters `status = 'effective'` (the old activity drops out); the as-known-at read
  (#1653) picks the newest revision known at K, so a cut before the supersession still shows the old header and a
  later cut shows only the new activity (the old one's pick is the cancelled retiring revision). The #1649
  rebuild verifier counts two revisions per superseded row and checks the generation's supersession rows. The
  #1673 re-point is unaffected: the cross-activity link is not a `supersedes_revision_id` link.
- **Grants.** `pdp_publisher`: `SELECT, INSERT` on `activity_supersessions`. `pdp_reader` (and so the verifier user):
  `SELECT`. `pdp_eraser`: column `SELECT (owner_id, old_activity_id, new_activity_id, retiring_revision_id,
  generation_id)` for that count. `pdp_migrator` (definer): `SELECT` on what the triggers read (`MIGRATOR_GUARD_COLUMNS`, also kept by the
  #1683 post-backfill revokes). No UPDATE or DELETE, no `GRANT OPTION`, no `*.*`.
- Tests: `tests/portfolio_db/test_activity_supersession_1607.py` (offline),
  `test_activity_supersession_live_1607.py` (live, restricted users, throwaway MySQL 8.4).

## 4. Pre-apply audit (owner runs at G2/G3)

Existing principals can reach new schemas through **global** or **wildcard** grants, which a new schema inherits
silently. Before apply, the owner runs and records (counts only, no data):

```sql
SELECT user, host FROM mysql.user
 WHERE Select_priv='Y' OR Insert_priv='Y' OR Update_priv='Y' OR Delete_priv='Y';   -- global privileges
SELECT user, host, db FROM mysql.db;      -- review every db pattern with an unescaped % or _ (wildcard)
SHOW GRANTS FOR '<fmp principal>'@'<host>';                                         -- per existing principal
```

Any FMP, AI or widget principal with `*.*` or an `openbb%`-style wildcard grant must be narrowed **before** the new
schemas are created (open question Q3 in [plan.md](plan.md)). SC-007 is then verified with `SHOW GRANTS`.

## 5. Explicit schema resolution per connection

FMP's `DatabaseConfig` prefers `user_settings` `mysql_*` over `DB_NAME`, which is why
`openbb_platform/tools/portfolio_utils/portfolio_utils/db_target.py` exists. The new components must not depend on
it or on any process-global database setting:

- Each component builds its own connection from its **own** settings block (proposed env names
  `PDP_MIRROR_DB_*`, `PDP_PORTFOLIO_DB_*`, `PDP_LEGACY_DB_*`), each with a **required** database name. No fallback
  to `DB_NAME`, `MYSQL_DATABASE`, `user_settings.json`, or `openbb_fmp_cached` configuration; a missing value is a
  startup error.
- Every block also takes `<prefix>TLS` (#1610): `required` (default; TLS mandatory, no plaintext fallback),
  `verify` (CA bundle in `<prefix>TLS_CA`, certificate and host name checked) or `disabled` (loopback host
  only). PyMySQL treats a missing or empty `ssl` argument as "preferred" and silently falls back to
  plaintext, so the shared helper `portfolio_utils/db_tls.py` always passes a non-empty `ssl` dict.
- The connection factory runs `SELECT DATABASE()` after connect and refuses a mismatch, and refuses
  `openbb_fmp_cache_test` / `openbb_fmp_cache` as a write target outright.
- Cross-schema SQL (mirror reads by the publisher, legacy reads by the importer) uses fully qualified
  `schema.table` names supplied from validated identifiers, never string-concatenated user input.
- Packages under `portfolio_db/`, `snaptrade_cache/` and `snaptrade/` must not import `openbb_fmp_cached` (AST
  import-boundary test).
- Tests use generated throwaway schema names (prefix `pdp_test_`) or SQL-text assertions, with dead `DB_*` and
  `MYSQL_*` and sockets blocked.
- Target instance: the owner-PC MySQL. The masterslab Docker MySQL is a test environment only.

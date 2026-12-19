# Portfolio data platform: operator runbook

Operator procedures for the SnapTrade/Fidelity connector and the canonical
`openbb_portfolio` store (issue #1585, program `portfolio-data-platform`).
Covers migration order, immediate rollback, recovery (including the read-only
rebuild verifier), the metrics allowlist, credential rotation/revocation and the
rollback drill.

All data in examples is synthetic. Replace `<...>` placeholders; never paste
real secrets, account numbers or balances into tickets, logs or shell history.

Related docs:

- [`deploy/docker/README.md`](../../deploy/docker/README.md): worker isolation,
  G3 owner steps, local erasure.
- [`specs/gh-1540-m1-offline-contract/privileges.md`](../../specs/gh-1540-m1-offline-contract/privileges.md):
  roles and grants.

## 1. Principles

- Every `migrate_*` module is a dry run unless `--apply`; grants are printed
  text only (`--emit-grants`), never executed by the module. The owner applies
  them as an admin account.
- Disabling the connector never deletes CSV evidence or accepted history
  (NFR-005). Rollback means "stop new connector data", not "remove data".
- Operational disablement does not revoke upstream authority. Rotate or revoke
  credentials separately (section 5).
- Run the Python commands from `openbb_platform/tools/portfolio_utils` with the
  project interpreter, e.g. `python -m portfolio_utils.portfolio_db.<module>`.

## 2. Migration apply order

Settings: `PDP_PORTFOLIO_DB_HOST/PORT/USER/PASSWORD` for `openbb_portfolio`
migrations (a `pdp_migrator` user), `PDP_MIRROR_DB_HOST/PORT/USER/PASSWORD/NAME`
for the mirror (`openbb_snaptrade_cache`). TLS is mandatory
(`<PREFIX>TLS=required|verify|disabled`; `disabled` only for a loopback host).
Targets other than the module's own schema are refused.

Standard sequence per migration. The `openbb_portfolio` modules get their flags
from the shared helper `portfolio_utils/portfolio_db/_migrate.py`; the two mirror
modules in `portfolio_utils/snaptrade_cache/` have their own argparse with the
same `--database`, `--apply`, `--yes` and `--emit-grants[=roles|tables]` flags:

```bash
python -m portfolio_utils.portfolio_db.<module>                       # dry run: DDL only
python -m portfolio_utils.portfolio_db.<module> --emit-grants=roles   # phase 1, owner applies as admin
python -m portfolio_utils.portfolio_db.<module> --apply               # asks to type the schema name (or --yes)
python -m portfolio_utils.portfolio_db.<module> --emit-grants=tables  # phase 2, owner applies as admin
```

Order and the special cases:

| Step | Module | Notes |
|---|---|---|
| 1 | `migrate_core`, `migrate_facts`, `migrate_publication` | Base canonical schema. Core and facts before publication. |
| 2 | `migrate_policy_uniqueness` | Only after `migrate_publication`. `--apply` only; no grants. |
| 3 | `migrate_owner_decisions` | Run `--emit-grants=roles`, then `--apply`, then apply `--emit-grants=tables` **immediately**. Until the table grants land, every reconciliation-decision INSERT fails with error 1143. |
| 3a | `migrate_decision_immutability` | #1626. Only after `migrate_owner_decisions` (it refuses to run otherwise). Dry run by default, then `--apply` as `pdp_migrator`; no grants (`BEFORE DELETE` trigger refuses every decision delete). Re-run is a no-op. |
| 4 | `migrate_connector_guards` | After `migrate_core`. Apply it and its phase-2 grants **before** deploying publisher code; otherwise every connector publish fails closed (1143). |
| 5a | `python -m portfolio_utils.snaptrade_cache.migrate_source_mirror` (mirror schema, `PDP_MIRROR_DB_*`) | Must be applied before 5c: the mirror erasure migration refuses to run unless `source_mirror_001` is recorded. |
| 5b | `migrate_erasure` (canonical) | Owner runs after a backup. Requires `migrate_publication`. |
| 5c | `python -m portfolio_utils.snaptrade_cache.migrate_mirror_erasure` (mirror, `PDP_MIRROR_DB_*`) | Owner runs after a backup. Both 5b and 5c are required before erasure can be enabled. |
| 5d | `migrate_erasure_hardening` (canonical, #1637) | Requires `migrate_erasure` (5b). Owner runs after a backup: `--emit-grants=roles`, `--apply`, `--emit-grants=tables`, and only then deploy the code that reads the ledger anchor (earlier code fails closed at every fence). Do not run an erasure between `--apply` and the code deploy. Details: privileges.md, "Erasure hardening (#1637)". |
| 6 | `migrate_auto_publish` (#1578) | Requires `migrate_policy_uniqueness`. `--emit-grants=roles` **before** `--apply` (the preflight reads with it), then `--emit-grants=tables` **immediately**: until then every policy INSERT or UPDATE fails with 1143. `--apply` refuses while an open auto-mode policy has no `account_id`. Enables no auto-publish by itself. |
| 7 | `migrate_pointer_rollback` (#1640) | Requires `migrate_erasure_hardening` (5d; the rollback reuses the publishers' erasure fence, which reads `erasure_ledger_anchors`). `--emit-grants=roles`, `--apply`, `--emit-grants=tables`, then create the rollback user (`REQUIRE SSL`, `pdp_pointer_rollback` as its only and default role) and set `PDP_POINTER_ROLLBACK_DB_HOST/PORT/USER/PASSWORD` for the import wizard and the operator CLI. Until then the rollback route answers 503. |
| 8 | `migrate_lifecycle_channel` (#1646) | After `migrate_core`. `--apply` only (no grants). Two guarded `ALTER TABLE` statements, each a no-op on re-run: an INSTANT `ADD COLUMN` of `channel` and `reason_sha256` on `connector_lifecycle_events`, then `ADD CONSTRAINT chk_lifecycle_reason_sha256 CHECK`, which on MySQL 8.4 **copies the table** (`ALGORITHM=COPY`; INPLACE fails with 1845) and blocks writes to it while it runs. The table is small; run this step in the maintenance window. Needed before the operator connector CLI's `--apply` (without it the CLI's change rolls back and exits 1, errno 1054); the wizard routes do not need it. |
| 9 | `migrate_generation_intervals` (#1643) | Requires `migrate_pointer_rollback` (7). Owner, after a backup, in this order only: (a) `--emit-grants=roles`; (b) `--apply`; (c) `--emit-grants=tables`; (d) deploy the code that writes and reads the in-force intervals, with every old publisher, rollback and erasure process stopped (the new code fails closed until (c): no publish, rollback or erasure commits); (e) `--backfill` (dry run: counts only); (f) `--backfill --apply`, immediately after (e); (g) **required, only after (f):** `--emit-revokes` and apply its text. It first sets the one-row closed flag (`generation_interval_backfill_closed`; from then on every `backfill` interval row is refused, by anyone, for good), then revokes the migrator's INSERT on `canonical_generation_intervals`, its INSERT and UPDATE on `generation_interval_backfill_sessions` and the backfill-only column SELECTs (SELECT on those tables and the trigger's chain columns stay, the INSERT trigger reads them as definer). Applied before (f), it closes the backfill without one. Until (g), only a migrator session can write a `backfill` row; no writer role has any grant on the gate tables. Never backfill before the deploy: old code moving a pointer after the backfill leaves a stale open interval that the new code closes late, and closed intervals cannot be corrected. The backfill only writes before each chain's first existing interval (the INSERT trigger refuses anything else), so re-running it writes nothing; until (f), as-of reads before a chain's first interval answer `miss`. Details: privileges.md, "Generation in-force intervals (#1643)". |
| 10 | `migrate_auto_decision_guard` (#1645) | Requires `migrate_owner_decisions` (3). `--emit-grants=roles` **before** `--apply` (it grants the trigger definer `SELECT (decided_by, tolerance)`; the column exists, so no 1143 window); no phase-2 grants. Adds a `BEFORE INSERT` trigger that refuses an `auto_policy` decision without the reconciler's `tolerance`, so the owner roles cannot insert a held automatic row that would block auto-publish. Before `--apply`, run the read-only preflight `SELECT COUNT(*) FROM reconciliation_decisions WHERE decided_by='auto_policy' AND (tolerance IS NULL OR JSON_TYPE(tolerance)<>'OBJECT')`; if it is non-zero, the owner reviews those refs (each such row holds auto-publish for its ref and cannot be deleted) and releases each with a hash-bound owner acceptance. Re-run is a no-op. |
| 11 | `migrate_publisher_decision_revoke` (#1670) | Independent of rows 3-10 (needs only `migrate_publication`); apply before, or in the same window as, row 10 (#1645), because that guard relies on the publisher having no INSERT on `reconciliation_decisions`. Owner applies `--emit-grants` (one `REVOKE IF EXISTS INSERT ON openbb_portfolio.reconciliation_decisions FROM 'pdp_publisher' IGNORE UNKNOWN USER`; warns and changes nothing on a database provisioned after #1606), then `--apply` as `pdp_migrator` records the version (no DDL). It removes the table-level INSERT the first `migrate_publication` granted, which let the publisher write `tolerance` and `owner_review_sha256`. Check below. Re-run is a no-op. |
| 12 | `migrate_owner_control_update_revoke` (#1674) | Requires only `migrate_core` (1); independent of the other rows. `--emit-grants=roles` (only ensures the role), `--apply` as `pdp_migrator` (no DDL; records the version), then `--emit-grants=tables`, applied in full: per table (`consent_policies`, `connector_bindings`, `account_source_links`) a `REVOKE IF EXISTS UPDATE ... FROM 'pdp_owner_control' IGNORE UNKNOWN USER` followed by the column `GRANT UPDATE (...)` current code grants. On MySQL 8.4 the revoke also silently drops the column UPDATE grants (no warning), on a newer database too; only the following GRANT restores them. Apply the tables text as one script that stops on the first error; if anything fails, re-run the whole text. Between REVOKE and GRANT the control plane gets 1142/1143, and if the GRANT is never applied, consent revocation, disconnect, link close and the mapping `lock_owner` read break. Removes the table-level UPDATE a pre-#1611 `migrate_core` granted. On a newer database the end state equals the start state. Check below. Re-run is a no-op. |
| 13 | `migrate_consent_revocation_final` (#1677) | Requires only `migrate_core` (1); independent of the other rows (row and step numbers may need renumbering at merge). `--emit-grants=roles` **before** `--apply` (it grants the trigger definer `SELECT (revoked_at)` on `consent_policies`; the column exists, so no 1143 window; without it every consent UPDATE, revocation included, fails with 1143), then `--apply` as `pdp_migrator`; no phase-2 grants. Adds a `BEFORE UPDATE` trigger that lets `revoked_at` go from NULL to a timestamp once and refuses any later change (back to NULL or to another time), for every account, so a consent revocation can never be undone. Control-plane revocation is unaffected. Re-run is a no-op. |
| 14 | `migrate_owner_control_binding_insert_revoke` (#1678) | Requires only `migrate_core` (1); independent of the other rows (either order with row 12). Owner applies `--emit-grants` (one `REVOKE IF EXISTS INSERT ON openbb_portfolio.connector_bindings FROM 'pdp_owner_control' IGNORE UNKNOWN USER`; warns and changes nothing on a database provisioned after #1678), then `--apply` as `pdp_migrator` records the version (no DDL). It removes the unused table-level INSERT every earlier `migrate_core` granted, which let the control plane add a binding for any owner or provider; no code creates bindings as that role. The column `UPDATE (state, secret_ref, disconnected_at)` survives the revoke on MySQL 8.4, so nothing is re-granted. Check below. Re-run is a no-op. |
| 15 | `migrate_erasure_repoint` (#1673) | Requires `migrate_erasure_hardening` (5d); independent of rows 6-14 (row and step numbers may need renumbering at merge). Owner, after a backup: `--emit-grants=roles`, `--apply` as `pdp_migrator`, `--emit-grants=tables`, then deploy the eraser code. Adds `erasure_revision_repoints` (append-only, ids only) and replaces `trg_activity_revisions_bu` with `trg_activity_revisions_bu_v2` (new first, then the old one dropped), which still refuses every revision UPDATE except the re-point of `supersedes_revision_id` that a ledger row's own INSERT trigger makes, together with the delete of the revisions it skips (one statement; `pdp_eraser` has no UPDATE on revisions). Erasure then re-points a kept revision's link off an erased SnapTrade-only revision to the nearest surviving predecessor (NULL when none survives) instead of failing with 1451. Eraser code deployed before the phase-2 grants fails closed (1143, `incomplete`) for any erasure that touches an activity revision; finish it with `erasure_ledger --reapply --apply` after the grants. Do not re-run `migrate_facts --apply` with its version row removed after this step without re-running this one: it would recreate the old trigger and block re-points. Details: privileges.md, "Erasure re-point (#1673)". Re-run is a no-op. |
| 16 | `migrate_activity_lifecycle` (#1683) | Requires `migrate_generation_intervals` (9) and `migrate_erasure_repoint` (15); apply after row 15. Owner, after a backup, in this order only: (a) `--emit-grants=roles`; (b) `--apply`; (c) `--emit-grants=tables`; (d) deploy the activity publisher and the eraser **together**, with every old publisher and erasure process stopped (until (c) the new code fails closed: no activity publish or erasure commits); (e) `--backfill` (dry run: counts only); (f) `--backfill --apply`; (g) **required, only after (f):** `--emit-revokes` and apply its text (sets `activity_lifecycle_backfill_closed`, then `REVOKE IF EXISTS` the migrator's backfill grants; the revokes keep every column the triggers of rows 5d, 9, 14 (#1673 `trg_activity_revisions_bu_v2`) and this row read as definer; re-running it is a no-op). The backfill records the lifecycle of every published activity revision without one, only when the stored `content_sha256` proves it under a pinned publisher version; a non-zero `lifecycle_unprovable` count exits 1 and leaves those revisions unrecorded (an as-known-at read that picks one answers `history_unavailable`); report the count to the owner, never the rows. Live data: nothing published yet (owner, #1653 Q6), so (f) is expected to record nothing. Details: privileges.md, "Activity revision lifecycle (#1653)". |
| 17 | `migrate_connector_binding_creation` (#1710, G-7) | Requires `migrate_connector_guards` (4); independent of rows 5-16 (row and step numbers may need renumbering at merge). `--emit-grants=roles` **before** `--apply` (it grants the trigger definer `SELECT (owner_id, provider, secret_ref, state)` on `connector_bindings`; the columns exist, so no 1143 window; without it every binding insert fails with 1143), then `--apply` as `pdp_migrator`; no phase-2 grants. `--apply` refuses (exit 2, count only) while any owner already has two bindings for one provider; resolve those first. Adds `UNIQUE KEY uq_connector_bindings_owner_provider (owner_id, provider)` and replaces `trg_connector_bindings_bi` with `trg_connector_bindings_bi_v2` (new first, then the old one dropped), which refuses, for every account including the admin, a second binding per owner and provider (in any state, so a second row can no longer hide a paused or disconnected one from the fetch gate), an initial state other than `consent_required`, a `secret_ref` outside `^[A-Za-z0-9._-]{1,64}\z` and a locked ref (the #1630 rule). The binding-creation step's checks (#1682) then also hold in the database. Re-run is a no-op. Details: privileges.md, step 16. |
| 18 | `migrate_erasure_lifecycle_guard` (#1703, #1704) | Requires `migrate_activity_lifecycle` (16); apply after row 16. Owner, after a backup: `--emit-grants=roles`, `--apply` as `pdp_migrator`, `--emit-grants=tables` (applied in full: it also revokes `pdp_eraser`'s DELETE on `activity_revision_lifecycles`), then deploy the eraser code. Replaces the re-point ledger's insert guard with `trg_erasure_revision_repoints_bi_v2` (also refuses a walk that skips an activity's `effective_revision_id`) and the lifecycle delete guard with `trg_activity_revision_lifecycles_erase_bd_v2` (refuses every direct delete), new guards first, then the old ones dropped; and, in one atomic `ALTER TABLE`, turns the lifecycle table's revision FK into `fk_activity_revision_lifecycles_revision_cascade` (`ON DELETE CASCADE`), so a lifecycle row goes only with its revision and stays when the revision delete fails (also under `DELETE IGNORE`). It needs no INSERT on the table, so it applies after row 16 (g). Between `--apply` and the deploy an erasure fails closed (`incomplete`; the old eraser still deletes lifecycle rows itself); finish it with `erasure_ledger --reapply --apply` after the deploy. Re-running `migrate_erasure_repoint` or `migrate_activity_lifecycle` with their version rows removed would recreate a v1 guard next to its v2 one; that is harmless (both must pass, and v2 is stricter). Details: privileges.md, "Erasure and lifecycle guard hardening (#1703, #1704)". Re-run is a no-op. |
| 19 | `migrate_connector_secret_ref_update` (#1726, G-7) | Requires `migrate_connector_binding_creation` (17). No new grants: `--emit-grants=roles` only repeats the migrator's `SELECT (secret_ref, state)` on `connector_bindings` (idempotent), then `--apply` as `pdp_migrator`. **Before `--apply`**, count (counts only, never the rows) the live bindings with an empty ref: `SELECT COUNT(*) FROM connector_bindings WHERE (secret_ref = '' OR secret_ref IS NULL) AND NOT (state <=> 'disconnected');`. A disconnect locks such a row as `locked:<binding id>`, which the new trigger refuses (the CLI would surface a raw database error), so repair each one first (set a valid `secret_ref` name, or disconnect it before this migration). `--apply` itself refuses (exit 2, `empty_secret_ref_not_disconnected` and the count only) while the count is non-zero. Replaces `trg_connector_bindings_bu` with `trg_connector_bindings_bu_v2` (new first, then the old one dropped), which refuses, for every account including the admin, an UPDATE that changes `secret_ref` (compared byte for byte and null-safe, so `SET secret_ref = NULL` under a non-strict `sql_mode` is refused too) to a value that neither matches `^[A-Za-z0-9._-]{1,64}\z` nor is exactly `locked:` plus the old value's first 64 characters (what a disconnect writes), and keeps the #1630 locked-ref rule. An UPDATE that leaves `secret_ref` unchanged is not checked, so a legacy row stays updatable. Messages are fixed and carry no value. Known limit (from #1630, unchanged): the locked-ref rule is one lock deep, so a ref locked twice by direct SQL (`locked:locked:X`) may be updated to `X`. Re-run is a no-op. Details: privileges.md, step 18. |
| 20 | `migrate_erasure_era` (#1751) | Requires `migrate_activity_lifecycle` (16). Owner, after a backup: `--emit-grants=roles` (only ensures `pdp_reader` and `pdp_migrator` exist), `--apply` as `pdp_migrator`, `--emit-grants=tables` (one column grant: `pdp_reader` `SELECT (erasure_era)` on `erasure_tombstones`), then deploy the eraser and the read API **together**. Adds `erasure_tombstones.erasure_era` (`ENUM('unproven','intervals') NOT NULL DEFAULT 'unproven'`) with `ALGORITHM=INSTANT`: metadata only, **no table copy** and no row rewrite. Every existing tombstone becomes `unproven` and is never re-marked (whether an old erasure was recorded cannot be proven), so the read API's pre-#1643 flag `p` keeps the interval-timing rule for it (fail-closed). New erasures write `intervals` only when every generation they delete had an in-force interval; `p` ignores those, which removes the spurious `erased_revisions_omitted` warnings and `history_unavailable` refusals for an erasure that leaves a chain with no generation. The value is write-once (`trg_erasure_tombstones_bu` refuses every UPDATE). Before the ALTER, `--apply` refuses (exit 2) any trigger on `erasure_tombstones` that no migration declares and verifies the definition, definer and `sql_mode` of both append-only triggers (#1727); on a mismatch it changes nothing: inspect with `SHOW CREATE TRIGGER`. Code deployed before `--apply` fails closed: an erasure rolls back (1054, `incomplete`; finish it with `erasure_ledger --reapply --apply` after the deploy) and as-known-at reads fail (1054, or 1143 before the grant). Details: privileges.md, step 19. Re-run is a no-op. |
| 21 | `migrate_sweep_classification` (#1634) | Requires only `migrate_facts`. `--emit-grants=roles` (only ensures `pdp_owner_control` and `pdp_reader` exist), `--apply` as `pdp_migrator`, `--emit-grants=tables` (`pdp_owner_control`: SELECT and a column INSERT on `sweep_classifications`, column SELECT on `accounts`/`instruments` ids; `pdp_reader`: SELECT). Until then the owner route `POST /owner/sweep-classification` answers 503 or fails closed and the readers keep `sweep_unresolved`. Details: privileges.md, "Sweep classification (#1634)". |
| 22 | `migrate_hold_release` (#1626) | Requires `migrate_owner_decisions` (3) and `migrate_decision_immutability` (3a). `--emit-grants=roles` **before** `--apply` (trigger definer `SELECT` on five `reconciliation_decisions` columns; no 1143 window), then `--apply` as `pdp_migrator`; no phase-2 grants. Appends `released` to `reconciliation_decisions.outcome` (`ALGORITHM=INSTANT`, no table copy) and adds a `BEFORE INSERT` trigger: a release must be an owner row bound to the same ref and review hash as an unreleased owner hold. An owner hold is then final for its candidate **unless the owner releases it for that exact hash**; the publishers honour the release only for that hash, and a release is never an approval. Owner decision 2026-12-18: a release clears the hold, so once every owner hold on a ref is released the ref is unblocked; an unreleased hold of any hash still blocks every candidate of that ref, and each candidate still needs an owner approval bound to its own hash. Deploy the release-aware code after `--apply`. Re-run is a no-op. Details: privileges.md, step 20. |
| 23 | `migrate_activity_supersession` (#1607) | Requires `migrate_erasure_lifecycle_guard` (step 17). `--emit-grants=roles`, `--apply` as `pdp_migrator`, `--emit-grants=tables`, **then** deploy the activity publisher and the eraser together. Before this step every activity publish and every erasure fails closed (1146/1142, nothing written). See privileges.md step 22 and "Activity supersession (#1607)". |

Check the publisher's decision grants (after step 11, and after any restore):

```sql
SHOW GRANTS FOR 'pdp_publisher';
```

The publisher's `SHOW GRANTS` line for `reconciliation_decisions` must contain no `INSERT` (real output is like ``GRANT SELECT ON `openbb_portfolio`.`reconciliation_decisions` TO `pdp_publisher`@`%` ``). Any `INSERT` on that table means step 11 was not applied: apply it, then re-check. An `INSERT` by a `pdp_publisher` user then fails with 1142 (or 1143 naming columns).

Owners of databases provisioned before #1606 should also re-review `decided_by='owner'` and tolerance decision rows created before the revoke, because decision rows cannot be attributed to a writer.

Check the owner-control grants (after step 12, and after any restore):

```sql
SHOW GRANTS FOR 'pdp_owner_control';
```

Each line for `consent_policies`, `connector_bindings` and `account_source_links` must contain no table-level `UPDATE`: only `SELECT, INSERT` and `UPDATE (<columns>)`. A bare `UPDATE` in the privilege list means step 12 was not applied: apply it, then re-check.

After step 14 the `connector_bindings` line must also contain no `INSERT`: only `SELECT` and `UPDATE (<columns>)`. An `INSERT` there means step 14 was not applied: apply it, then re-check.

Other modules: `migrate_mapping` and `migrate_compat` require
`migrate_publication`; `migrate_compat_views` requires `migrate_core` and takes
`--legacy-schema <name>`. Details are in each module docstring.

Check what is recorded: `schema_migrations` in each schema holds
`(name, version)` rows; a re-run of `--apply` skips a recorded migration.

### Trigger-mismatch refusal (#1681, #1727)

`--apply` never trusts a trigger by its name alone. This applies to every
`openbb_portfolio` migration and to both mirror migrations
(`migrate_source_mirror`, `migrate_mirror_erasure`). It refuses with exit 2 and
does not record the version in two cases:

- **A trigger exists under an expected name, but its definition differs.**
  Output: `aborted: <trigger> exists but differs from this migration (<fields>)`.
  The mirror modules print `refusing: ...` on stderr instead. `<fields>` lists
  only field names: `statement` (the body, compared with whitespace collapsed),
  `timing`, `event`, `table`, `definer` (must be the applying account,
  `CURRENT_USER()`), `sql_mode` (must equal the applying session's
  `@@SESSION.sql_mode`) or `missing`.
- **An undeclared trigger is on a guarded table.** Output: `unexpected trigger
  <trigger> on <table>: no migration declares it`. The table must carry only
  the triggers that the migrations declare for it. A trigger under any other
  name is refused, for example one ordered with `FOLLOWS` that rewrites `NEW`
  after the guard has run.

Remedy (owner, as admin, after a backup):

1. Inspect the trigger without changing it: `SHOW CREATE TRIGGER <trigger>;`.
   Note its definer and `sql_mode`, and where it came from. A trigger nobody
   created on purpose is a security event, so keep its text with the incident
   notes before you drop it.
2. Drop it: `DROP TRIGGER <trigger>;`.
3. Re-run the same migration's `--apply` as `pdp_migrator` (for the mirror, as
   the account that applies the mirror migrations). The migration then creates
   the trigger it declares, with the right definer and `sql_mode`.

A `sql_mode`-only difference means the trigger was created by a session whose
`sql_mode` differs from the migrator's (for example a client that sets its own
mode). Apply migrations from the documented client with the server default
`sql_mode`. Do not change the session mode to match a trigger you did not
create.

Erasure prerequisites on the Docker host (once, before `compose up` of the
import wizard and the worker):

```bash
sudo install -d -o 1000 -g 1000 -m 0700 /mnt/data2/openbb-erasure   # or $OPENBB_ERASURE_DIR
deploy/docker/compose.sh run --rm --user 1000:1000 \
    import-wizard python -m portfolio_utils.portfolio_db.erasure_ledger --create
```

`PDP_ERASURE_LEDGER` (`/erasure/erasure.ledger` in the compose file) must name
an absolute path. The wizard has it read-write, the worker read-only. Keep a
copy of the ledger outside the database backups. Set `PDP_ERASER_DB_*` (a user
holding only `pdp_eraser`) **only during an erasure window** and unset it
afterwards; without `PDP_ERASER_DB_USER` erasure answers 503.
If a superseded activity (#1607) also has a link from another source (e.g. a CSV import), its effective revision is the SnapTrade retiring revision, so erasure is refused with `shared_activity_effective` and nothing is erased (fail-closed); the owner/admin resolves that activity first, then retries.

### Create the connector binding (#1682)

Once per owner and provider, before the owner's first consent approval. No
module creates a `connector_bindings` row and no service role may (#1678); the
owner does it here as the admin account that applies the `--emit-grants` text.
Why an operator step and not a role, and the threats each check closes:
privileges.md, "Binding creation (#1682)". Live SnapTrade onboarding is owner
gate G3 (#1575/#1576).

Preconditions:

- Steps 1, 4 (`migrate_connector_guards` with its phase-2 grants: the insert
  trigger reads the locked refs as definer, or the insert fails 1143), 5b and 5d
  are applied, and the erasure ledger exists.
- `IMPORT_WIZARD_OWNER_ID` is set; the owner UUID below must equal it and exist
  in `owners`.
- `SNAPTRADE_WORKER_CREDENTIAL_REF` is set; the `secret_ref` below must equal it,
  match `^[A-Za-z0-9._-]{1,64}\z` and never have been used by this owner (a
  disconnect locks a name for good). It is a secret-store **name**, never the
  key.
- The erasure fence is open: `python -m portfolio_utils.portfolio_db.erasure_ledger
  --owner <owner-uuid>` prints one JSON object with `"fence": "open"` (#1695). If the
  ledger or the database holds any SnapTrade tombstone for the owner, stop: reconnecting
  after an erasure is an open owner decision (privileges.md, "Erasure (#1580)").

Three guards are operator preconditions that the SQL cannot check: the owner
UUID equals `IMPORT_WIZARD_OWNER_ID`, `@ref` equals
`SNAPTRADE_WORKER_CREDENTIAL_REF`, and the ledger fence is open (above). The
other guards (owner exists, ref naming, no binding, no tombstone) are in the
`INSERT ... WHERE` of one `REPEATABLE READ` transaction, so a failed check
inserts nothing. Keep the isolation line: under `READ COMMITTED` the locking
read takes no gap lock, and two concurrent runs can both insert.

```sql
SET @owner = '<owner-uuid>', @ref = '<secret-store-name>', @id = UUID();
SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION;
SELECT COUNT(*) FROM openbb_portfolio.owners WHERE id = @owner;                 -- expect 1
SELECT COUNT(*) FROM openbb_portfolio.connector_bindings
 WHERE owner_id = @owner AND provider = 'snaptrade' FOR UPDATE;                 -- expect 0 (locks the key range)
SELECT COUNT(*) FROM openbb_portfolio.erasure_tombstones
 WHERE owner_id = @owner AND provider = 'snaptrade';                            -- expect 0
INSERT INTO openbb_portfolio.connector_bindings (id, owner_id, provider, secret_ref, state)
SELECT @id, @owner, 'snaptrade', @ref, 'consent_required' FROM DUAL
 WHERE @ref REGEXP '^[A-Za-z0-9._-]{1,64}\\z'                                -- \z, not $: $ also matches before a trailing newline
   AND EXISTS (SELECT 1 FROM openbb_portfolio.owners WHERE id = @owner)
   AND NOT EXISTS (SELECT 1 FROM openbb_portfolio.connector_bindings
                    WHERE owner_id = @owner AND provider = 'snaptrade')
   AND NOT EXISTS (SELECT 1 FROM openbb_portfolio.erasure_tombstones
                    WHERE owner_id = @owner AND provider = 'snaptrade');
SELECT ROW_COUNT();                                                             -- expect 1
COMMIT;   -- or ROLLBACK if any "expect" line differs
```

Rules:

- One binding per owner and provider, ever. A new credential is a reconnect
  with a new `secret_ref` on the existing row (section 5), never a second row:
  the control plane and the worker act on the first row by id, so a second row
  can hide a paused or disconnected one.
- State is always `consent_required`, never `ready`; the owner's consent
  approval in the wizard moves it to `ready`.
- Known audit gap: the step writes no `connector_lifecycle_events` row (the
  event ENUM has no creation event); only the binding's `created_at` records
  it. Note the date in the owner's change log.
- Never `UPDATE` or `DELETE` a binding by hand; every later change goes through
  the wizard or `connector_cli` (section 3, step 1; section 4, step 3).

Check (no secret in the output):

```bash
python -m portfolio_utils.portfolio_db.connector_cli status --owner <owner-uuid> --provider snaptrade
```

It must show `connection_state` `consent_required`. Then the owner approves
consent in the wizard (`ready`), and the worker can be enabled (section 4,
step 4).

## 3. Immediate rollback (PRD section 21, steps 1-6)

Controls are owner-only HTTP routes on the import wizard. Every route except
`/health`, `/widgets.json` and `/apps.json` needs the widget bearer token
(`Authorization: Bearer <IMPORT_WIZARD_TOKEN>`, from `IMPORT_WIZARD_TOKEN_FILE`);
the control routes also need an owner session cookie and the `X-CSRF-Token`
header (kept in `hdr` below). Keep both secrets in files, never in command arguments (they would show
in the process list):

```bash
W=<import-wizard-base-url>     # https://..., or http://localhost... (see below)
umask 077
printf 'Authorization: Bearer %s\n' "$(cat <widget-token-file>)" > hdr   # printf is a shell builtin
jq -n --rawfile s <owner-secret-file> '{secret: ($s | sub("\\s+$"; ""))}' \
  | curl -s -c jar -H @hdr -H 'Content-Type: application/json' \
         -X POST "$W/owner/session" --data-binary @-            # returns csrf_token
CSRF=<csrf_token from the response>
printf 'X-CSRF-Token: %s\n' "$CSRF" >> hdr     # CSRF header goes in the header file too
```

The owner cookie carries the `Secure` flag by default
(`IMPORT_WIZARD_OWNER_COOKIE_SECURE`, `0` only for a plain-HTTP loopback
deployment), and curl drops Secure cookies over plain `http://`. So `W` must be
the HTTPS URL or a localhost URL. The cookie path defaults to `/import`
(`IMPORT_WIZARD_OWNER_COOKIE_PATH`), so `W` must include the prefix the wizard
is served under. All later `curl` calls below add `-H @hdr`.

**Step 1: disable scheduling and increment the policy epoch.** Pause through
the wizard route, or, without the wizard, with the operator CLI (#1646):

```bash
curl -s -b jar -H @hdr -X POST "$W/connectors/snaptrade/pause"
# or, on the host, without the wizard (dry run first, then --apply):
python -m portfolio_utils.portfolio_db.connector_cli pause --owner <owner-uuid> --provider snaptrade --reason-file <reason-file>
python -m portfolio_utils.portfolio_db.connector_cli pause --owner <owner-uuid> --provider snaptrade --reason-file <reason-file> --apply
# stop the scheduler itself
deploy/docker/compose.sh --profile snaptrade stop snaptrade-worker
# then set SNAPTRADE_WORKER_ENABLED=false in secrets.env and run remote.sh up
```

Pause is a control change: it always increments the owner's policy epoch and
returns `policy_epoch`. Use `POST /connectors/snaptrade/disconnect` with body
`{"confirm": "disconnect"}` (CLI: `connector_cli disconnect ... --confirm
disconnect --apply`) instead when the binding must not resume (it also
revokes local consent and locks the credential reference, see section 5; the
lifecycle text shown to the owner is at `GET /connectors/snaptrade/lifecycle`).

The CLI calls the same control-plane methods as the routes (same state checks,
epoch bump, lifecycle event and publish fences). It is a dry run unless
`--apply`, and prints JSON with states and epochs only (`status` prints the fixed
status fields). It needs `PDP_PORTFOLIO_DB_*` (a `pdp_owner_control` user, TLS
required) and `IMPORT_WIZARD_OWNER_ID`. It refuses an `--owner` other than that
id (`owner_mismatch`). It records `channel = operator_cli` and the SHA-256 of
the reason file (CRLF normalised to LF, Unicode NFC, stripped). It does not
store the reason text, but an unsalted hash can confirm a guessed reason; keep
the file. `--reason-file` is optional for pause and resume and required for
`disconnect --apply` (refused `reason_required` without it). It needs
`migrate_lifecycle_channel` (section 2, step 8); a dry run checks for it and,
when it is missing, adds `"migration_missing": "apply migrate_lifecycle_channel"`
and exits 2. Exit codes: 0 ok, 2 refused (nothing written), 1 failure. Reconnect is not offered (wizard only). In the
Docker deployment run it in the wizard image, which reads the same
`runtime.env`: `deploy/docker/compose.sh run --rm import-wizard python -m
portfolio_utils.portfolio_db.connector_cli ...`.

Two limits of the CLI (G-3):

- In its `status` (and the `status` block after `--apply`), `queued_jobs`,
  `last_successful_retrieval_at` and `last_publication_at` are always `0` /
  `null`, as on the wizard status route: neither reads the job queue or the
  publication history. `queued_jobs: 0` does **not** mean the queue is
  drained; check the worker (step 2) for that.
- The CLI acts on the database (`openbb_portfolio`), which is what the publish
  and worker fences read, so a CLI pause fences them. The wizard's own status
  page reads its configured control store: with `IMPORT_WIZARD_CONTROL_STORE`
  at its in-memory default (the compose default) that page is not the source
  of truth and will not show a CLI pause. Set `IMPORT_WIZARD_CONTROL_STORE=mysql`
  for the wizard and the CLI to agree.

**Step 2: fence pending publications and stop the worker.** The epoch bump in
step 1 does this: a batch fetched earlier is refused as `policy_epoch_changed`,
a current-epoch batch is refused as `connector_paused` or
`connector_disconnected`. The worker never interrupts a resource mid-batch and
has a 120 s stop grace period. Confirm with
`curl -s -b jar -H @hdr "$W/connectors/snaptrade/status"` or
`python -m portfolio_utils.portfolio_db.connector_cli status --owner <owner-uuid>`
(`blocked: true`, `blocked_reason`) and
`compose.sh --profile snaptrade run --rm snaptrade-worker health` (exit 0
healthy, otherwise non-zero).

**Step 3: revert active source pointers to the prior approved source.**
An owner decision moves one account's effective `positions` or `balances`
generation back to an earlier accepted generation (#1640). It never deletes or
edits facts; it records an append-only `pointer_rollback_decisions` row (owner,
channel, reason, from/to generation, SHA-256). It is refused while steps 1-2
are not done for that account (`connector_fence_open`: the SnapTrade binding
must be `paused` or `disconnected`, or the account's SnapTrade link excluded).
Activities are out of scope (they have per-activity revision pointers). Needs
`PDP_POINTER_ROLLBACK_DB_*` (section 2, step 7).

List the chain (owner session needed; no CSRF for a GET). The newest earlier
committed non-SnapTrade generation is marked `"suggested": true`; any other
earlier accepted generation may be chosen:

```bash
A=<account-uuid>; RES=positions          # or balances
curl -s -b jar -H @hdr \
  "$W/owner/pointer-rollback?account_id=$A&resource=$RES" \
  | jq '{effective_generation_id, rolled_back,
         generations: [.generations[] | {generation_id, generation_no, source_kind,
                                         receipt_status, effective, suggested}]}'
```

Check (dry run, writes nothing), then apply. Put the reason in a file so the
body is built by jq, never by hand. The route keeps only `sha256:<hex>` of the
normalised reason in the decision row, the same value the operator CLI stores
for the same reason file (#1714):

```bash
TO=<target generation_id>; CUR=<effective_generation_id from the listing>
body() { jq -n --arg a "$A" --arg r "$RES" --arg to "$TO" --arg cur "$CUR" \
  --rawfile why <reason-file> --argjson dry "$1" \
  '{account_id: $a, resource: $r, to_generation_id: $to,
    expected_current_generation_id: $cur, reason: ($why | sub("\\s+$"; "")),
    dry_run: $dry}'; }
body true  | curl -s -b jar -H @hdr -H 'Content-Type: application/json' \
               -X POST "$W/owner/pointer-rollback" --data-binary @-
body false | curl -s -b jar -H @hdr -H 'Content-Type: application/json' \
               -X POST "$W/owner/pointer-rollback" --data-binary @-
```

A refusal is HTTP 409 with a `reason` code: `stale_pointer` (list again),
`target_not_earlier`, `target_not_accepted`, `target_erased`,
`connector_fence_open` (finish steps 1-2),
`restore_fence_closed` / `connector_erased` (SnapTrade target behind the
erasure fence). Without the wizard, the operator CLI does the same with channel
`operator_cli` (dry run unless `--apply`; `PDP_POINTER_ROLLBACK_DB_*` in the
environment, never on the command line). Like `connector_cli`, it refuses unless
`--owner` equals `IMPORT_WIZARD_OWNER_ID` (so do `erasure_ledger --owner` and
`rebuild_verifier`). The reason is read from a file and only its SHA-256 is
stored (#1696). The removed inline `--reason` is refused with
`{"refused": "reason_flag_removed"}` without echoing its text (#1714). Any other
argument error (a mistyped flag, a bad choice) prints only
`{"refused": "arguments_invalid"}` on stderr, here and in `connector_cli`
(#1740). A reason is one line on every channel: the route and every reason
file refuse an interior line break or other control character
(`reason_invalid`; a final newline is fine) (#1740). **Rule:** the reason is
stored as an unsalted SHA-256 digest, which can be guessed with a dictionary, so
a reason must never contain secrets, credentials, account numbers or personal
data (owner decision, #1740):

```bash
python -m portfolio_utils.portfolio_db.publish.pointer_rollback list \
    --owner <owner-uuid> --account "$A" --resource "$RES"
python -m portfolio_utils.portfolio_db.publish.pointer_rollback rollback \
    --owner <owner-uuid> --account "$A" --resource "$RES" \
    --to "$TO" --expect-current "$CUR" --reason-file reason.txt       # add --apply
```

**Redacting pre-#1714 raw reasons (#1740, one-off, owner).** Decisions the
owner route wrote before #1714 (and older operator CLI rows) may hold the reason
text. `redact_rollback_reasons` rewrites each reason that is not already
`sha256:<hex>` to the hash the CLI and route store today, printing counts only.
It is an owner-approved exception to the append-only rule: as the migrator
(`PDP_PORTFOLIO_DB_*`, the trigger's definer) it checks
`trg_pointer_rollback_decisions_bu` is exactly the migration's, drops it,
updates `reason` only in one transaction, and re-creates and re-verifies the
same trigger (`trigger_restore_failed`, exit 1, if it cannot: recreate it from
the `migrate_pointer_rollback` dry-run DDL at once). The rollback role has no
UPDATE, but the trigger guards every owner's and account's decisions, so run
the script with no other admin or root session open and the rollback route idle
(wizard stopped, no operator CLI running); it takes no table lock. If a run is
killed between the drop and the re-create, a re-run refuses `trigger_missing`;
then run `redact_rollback_reasons --restore-trigger`, which re-creates and
verifies the migration's exact trigger and refuses `trigger_present` if one
exists. `decision_sha256` is left as written: it still commits to the original
decision but can no longer be recomputed from a redacted row. Take a backup
first:

```bash
python -m portfolio_utils.portfolio_db.redact_rollback_reasons --emit-grants  # run the GRANT
python -m portfolio_utils.portfolio_db.redact_rollback_reasons               # counts only
python -m portfolio_utils.portfolio_db.redact_rollback_reasons --apply       # then the REVOKE
```

The rollback stays in place only while SnapTrade stays stopped for the account:
a later accepted publish supersedes it once the connector resumes and the link
is included. Read paths label the generation `rolled_back`.

As-of history (#1643): every pointer move records the period each generation was
in force (`canonical_generation_intervals`), so as-of reads stay exact after any
sequence of rollbacks, publishes and erasure restores. A rollback to a
generation older than one an earlier rollback restored is allowed (the #1640
`history_conflict` refusal is gone). An as-of instant when an erased generation
was in force answers `miss` with the warning `generation_erased`.

**Step 4: keep historical receipts and source versions.** Nothing to run.
Do not run erasure, `DELETE` or any prune on `openbb_portfolio` or
`openbb_snaptrade_cache` (retention guard in
`portfolio_utils/snaptrade_cache/retention.py` refuses brokerage schemas).
CSV-derived rows (`csv_import`, `csv_legacy`, `manual`) cannot be deleted even
by `pdp_eraser` (delete-guard triggers).

**Step 5: continue read-only local analytics.** The canonical reader and
widgets keep serving stored data; verify with the drill (section 6).

**Step 6: rotate or revoke credentials if compromise is suspected.** See
section 5. Pause or disconnect alone does not revoke the SnapTrade key.

End the session when done: `curl -s -b jar -H @hdr -X POST "$W/owner/session/end"`, then delete `jar` and `hdr`.

## 4. Recovery

Resume only after confirming account identity, read-only permissions, scope,
source dates and the last committed receipt/checkpoint.

1. Check the erasure fence (after any database restore, before enabling jobs):

   ```bash
   python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid>            # {"fence": "open"|"closed", ...}
   python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --reapply  # dry run
   python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --reapply --apply
   ```

   While the ledger names a tombstone the database lacks, the worker fetches
   nothing and publishers refuse (`restore_fence_closed`). `--reapply --apply`
   needs `PDP_ERASER_DB_*` (eraser) and `PDP_PORTFOLIO_DB_*` (a
   `pdp_owner_control` user); unset the eraser settings afterwards. Refusal
   codes: `ledger_missing`, `ledger_corrupt`, `ledger_unconfigured`,
   `ledger_exists`, `erasure_pending`. A restored secret must not resurrect
   revoked access: an erased binding or secret-reference name is refused
   forever.
2. Local check of settings and secrets, no network:
   `compose.sh --profile snaptrade run --rm snaptrade-worker check`.
3. Resume the control plane: `POST /connectors/snaptrade/resume` (or
   `python -m portfolio_utils.portfolio_db.connector_cli resume --owner
   <owner-uuid> --provider snaptrade [--reason-file <file>]`, dry run, then
   `--apply`; the reason file is optional here) works only
   from state `paused` and moves the binding to `ready`, or to
   `consent_required` when consent was revoked meanwhile (approve it again).
   After a disconnect use `POST
   /connectors/snaptrade/reconnect` with a **new** `secret_ref`; the binding is
   `verifying` until the continuity check passes, and a mismatch goes to owner
   review (`mapping_required`). Re-approve consent in the wizard first.
4. Re-enable the worker (`SNAPTRADE_WORKER_ENABLED=true`, `remote.sh up`,
   `compose.sh --profile snaptrade up -d snaptrade-worker`). Let a normal run
   re-fetch the overlapping window; never edit watermarks or schedule state to
   hide a failed run.
5. Review and publish through the normal owner review path. Nothing publishes
   automatically unless the owner holds an open account-scoped auto-publish
   policy (#1578); revoke it (`POST /connectors/snaptrade/auto-publish-policies/revoke`)
   to keep every batch in review. A newer accepted publish supersedes a
   pointer rollback (section 3, step 3).

### Verify a generation against its retained evidence (SC-017)

Read-only. Use it after a restore, before trusting an old generation, or when a
reader shows numbers you doubt. It rebuilds one accepted canonical generation
from retained evidence with the publisher's own normalization and hash code and
compares it with the stored receipt and hashes:

```bash
python -m portfolio_utils.portfolio_db.rebuild_verifier --emit-grants   # owner applies once
python -m portfolio_utils.portfolio_db.rebuild_verifier --owner <owner-uuid> \
  --account <account-uuid> --resource positions --generation <generation-id-or-number>
```

Settings: `PDP_VERIFIER_DB_*` (a user holding all of `pdp_reader` and
`pdp_mirror_reader`, which include amount columns, plus the emitted
`pdp_generation_verifier` column grants; see privileges.md).
`--mirror-schema` names the mirror schema on the same server (default
`openbb_snaptrade_cache`); `--no-mirror` skips the mirror rebuild.

What it compares:

- positions and balances: the snapshot rows rebuilt into a candidate, whose hash
  must equal the snapshot's, the receipt's, the accepted decision's ref and the
  owner's reviewed hash; row counts, receipt target/source/status, as-of and
  lineage;
- SnapTrade generations: the mirror batch named by `source_ref` (complete, same
  adapter version and row count, linked to the account), with the fields the
  mirror carries (units, price, currency, cash-equivalent flag, cost basis when
  its semantics are stated; balance amounts) replacing the stored ones before
  re-hashing; the other fields are listed as `carried_fields`;
- activities: each revision of the checkpoint rebuilt and re-hashed; the batch
  hash itself is `not_rebuildable` (unchanged rows write nothing).

What a `match` does not prove (SC-017 is partial):

- Only SnapTrade positions and balances are rebuilt from independent evidence
  (the mirror), and only for the fields the mirror carries.
- Fields the mirror does not carry (for example market value) are checked only
  against the receipt hash. That hash is a plain SHA-256 over stored values, so
  a consistent edit that recomputes the hashes passes.
- CSV and legacy generations get internal-consistency checks only.
- Activities: revision hashes are self-hashes and the batch hash is not
  rebuildable, so deleting a revision while adjusting `record_counts` passes.
- Typed mirror rows are trusted, not checked against their payloads here.
- `source_ref` is not part of the publisher's hash; repointing it is caught only
  through the snapshot's lineage row.
- Deleting the account's `account_source_links` rows together with a
  `source_kind` flip and a repointed `source_ref` (the same storage-level
  tampering) returns a plain `match`.
- No production writer yet produces SnapTrade `batch:` source refs or SnapTrade
  instrument aliases, so on real data a SnapTrade positions generation currently
  ends as `evidence_missing`.

"Is SnapTrade" is read from the account's `account_source_links` as well as the
stored `source_kind`. When the mirror rebuild is required (a SnapTrade-linked
account) but does not run (`--no-mirror`, a SnapTrade activity checkpoint, or a
non-SnapTrade generation with no mirror batch on a linked account), the answer is
`match_without_mirror`, never `match`.

Output is one JSON object with ids, counts, check states and 12-character hash
prefixes, never amounts, symbols, account or instrument ids. Exit codes: `0`
match, `7` match without the required mirror rebuild, `3` mismatch
(`mismatches` and `field_mismatches` name the parts), `4` evidence missing
(snapshot rows, alias or mirror batch no longer retained), `5` erased, `6` not
found, `2` refused input, `1` failure (a database error prints the error class
and errno only). A mismatch is an integrity incident: stop publication
(section 3, step 1) and keep the evidence; do not "fix" rows by hand.

`erased` needs account- and target-scoped evidence: the generation's own receipt
is marked `erased`, or the generation row is gone, the account has a SnapTrade
link to a binding with an erasure tombstone, and a SnapTrade receipt of that
target is marked `erased`. Even then a generation that never existed on that
account cannot be told apart, because erasure deletes the generation row and
receipts carry no account id. With owner-level evidence only, the answer is
`not_found` with `erasure_possible: true`. Generation numbers are reused after
an erasure, so name an erased generation by its id.

The run is one `READ ONLY` transaction. It holds shared metadata locks on every
table it read until the rollback, so it can delay concurrent DDL or migrations;
do not run it while a migration is being applied.

Live test on a throwaway database: `scripts/pdp_rebuild_verifier_live.sh
<python-executable>` (`mysql:8.4` on a free random `127.0.0.1` port, never 3306,
`PDP_LIVE_PORT` overrides; synthetic data; the container and the password file
are removed afterwards).

## 5. Credential rotation and revocation

Never print, log or commit any of these values.

SnapTrade API key pair (client id and consumer key):

1. Local disconnect first (`POST /connectors/snaptrade/disconnect`,
   `{"confirm": "disconnect"}`; what it does and does not do is listed at
   `GET /connectors/snaptrade/lifecycle`) so the old reference is locked
   (`locked:<ref>`) and old key files are refused (`credential_locked`). It is
   local only and does not revoke anything at SnapTrade.
2. Then rotate or delete the key in the SnapTrade dashboard (official control);
   a local pause or disconnect does not revoke it. If SnapTrade-side erasure is
   wanted, the owner follows SnapTrade's own deletion process; it can affect
   other apps sharing the Personal connections.
3. Put the new pair in `SNAPTRADE_CLIENT_ID` and `SNAPTRADE_CONSUMER_KEY` in
   `secrets.env`, choose a **new** `SNAPTRADE_WORKER_CREDENTIAL_REF` (the same
   name as before is refused), run `remote.sh up` to re-render the secret
   files, approve consent again, then reconnect with the new `secret_ref`.
4. `SNAPTRADE_MIRROR_KEYS` (payload encryption keys) are not upstream
   credentials; rotate by adding a new key id and making it `active`, and keep
   the old key until old payloads are no longer needed (losing it makes stored
   payloads unreadable). Back the line up with the other secrets.

G0 consent and the live SnapTrade probe (#1711):

1. `python -m portfolio_utils.snaptrade.probe --live --g0-consent <policy-version>`
   needs `IMPORT_WIZARD_CONTROL_STORE=mysql`, `IMPORT_WIZARD_OWNER_ID` and the
   `PDP_PORTFOLIO_DB_*` settings in the same environment. It reads the owner's
   `consent_policies` row for that version and refuses unless it is an
   unrevoked, unexpired G0 approval (`gate_ref` `G0-1543`) for the current
   `G0_POLICY_VERSION` in `portfolio_utils/snaptrade/g0_consent.py`. A refusal
   prints a fixed reason token; no SnapTrade call is made (the consent store
   may have been read). `--live --include-orders` is always refused: orders
   cannot be approved.
2. Re-consent after a revocation needs a code change. `consent_policies` is
   unique on (owner_id, provider, policy_version) and a revoked row keeps its
   key, so the same `G0_POLICY_VERSION` can never be approved again. Bump the
   constant (and the #1543 packet's `policy_version`), ship it, then have the
   owner approve the new version.

Database roles (`pdp_sync_writer`, `pdp_publisher`, `pdp_owner_control`,
`pdp_owner_reviewer`, `pdp_eraser`, `pdp_migrator`, `pdp_reader`, ...):

1. Create the replacement MySQL account holding only the same role, with
   `REQUIRE SSL`; change the `PDP_*_DB_USER/PASSWORD` settings (worker:
   `PDP_SYNC_DB_*` and the `snaptrade_sync_db_password` secret file) and
   restart the affected service.
2. `DROP USER` (or `ALTER USER ... ACCOUNT LOCK` first) for the old account;
   `KILL` its open connections.
3. `pdp_eraser` credentials exist only during an erasure window; remove them
   afterwards. The owner secret for the wizard (`IMPORT_WIZARD_OWNER_SECRET_FILE`)
   is rotated by replacing the file and restarting the wizard; open sessions
   die with the process.
4. If a backup holding an old credential was restored, treat that credential as
   compromised and rotate it.

## 6. Rollback drill (SC-014, AT-25)

Automated, on a throwaway database only:

```bash
scripts/pdp_rollback_drill.sh <python-executable>
```

It starts `mysql:8.4` with `--rm` bound to `127.0.0.1:34063` (never 3306,
never a shared host), runs
`openbb_platform/tools/portfolio_utils/tests/portfolio_db/test_rollback_drill_live.py`
(marker `integration`, skipped unless `PDP_DDL_SMOKE_DSN` is set), then stops
the container (only if the script started it; the name is unique per run) and
deletes the temporary password file. The script exports the isolation variables
(temp `HOME`, dead `DB_*`/`MYSQL_*`) itself.

What it proves with synthetic data: CSV and SnapTrade position snapshots,
balances and activities are published, and synthetic Bank of America checking and
card files are imported through the import wizard (`extract_bofa` and
`SqlTarget.publish`) into a scratch legacy schema; the connector is paused then disconnected through
the real control plane; stale-epoch, paused and disconnected SnapTrade batches
(position snapshots, balances and activities) are refused; every column of every
row in the snapshot, position, balance, generation, receipt, lineage and activity
tables is unchanged (full-row comparison), as is every row of every table in the
scratch legacy schema (including `bank_transactions`, the BofA flows) and of every
compat view (`compat_portfolio_positions`, `compat_portfolio_basket` and each
`legacy_*` view); new CSV snapshot, CSV balances and CSV activity publishes still
succeed, the earlier rows are still present, and a BofA re-import still works
(all rows skipped as duplicates). It makes no SnapTrade or brokerage call.

BofA note: Bank of America is a CSV import source of the wizard, not a
connector. Its transactions live only in the legacy `bank_transactions` table
(read through `legacy_bank_transactions`); the PDP canonical schema has no BofA
fact table, so the connector control plane cannot touch it. The drill therefore
asserts the legacy rows are unchanged; no PDP-DB BofA path is invented.

Not covered: the `legacy_import` `csv_legacy` backfill path (legacy to canonical);
it is not part of the drill.

## 7. Allowed and forbidden operational metrics

Allowed (counts, durations, categories, ages, states):

- connection state and blocked-reason class; policy epoch number
- counts of approved and excluded accounts
- run duration, pages fetched, counters in the worker health file
- generic error categories and reason codes (for example `credential_locked`)
- reconciliation exception counts
- age of provider and publication timestamps; freshness state
- queue depth (`queued_jobs`), job state
- evidence bytes and budget counters
- HTTP status codes and latencies

The shipped surfaces already follow this: `GET /connectors/<provider>/status`
returns only the fixed `STATUS_FIELDS` set in
`portfolio_utils/portfolio_db/connector_control.py` (provider, read-only flag,
configured flag, connection state, blocked flag and reason, epoch, queued jobs,
last retrieval and last publication timestamps); the
worker health file has a fixed field set (state, reason, timestamps, counters,
failures, freshness).

Forbidden in any log, metric, label, trace, ticket or dashboard:

- account numbers, account names or labels (use masked or hashed refs only)
- symbols held, per-account symbols, instrument identifiers per account
- balances, position quantities, market values, cost basis, transaction
  descriptions or amounts
- raw URLs containing identifiers or secrets, raw provider bodies, request or
  response signatures, API keys, consumer keys, owner secrets, CSRF tokens
- owner ids, binding ids or secret-reference names (use counts or hashes)
- personal names, emails, absolute filesystem paths with a username

If a metric needs a dimension, use a closed enum (state, resource kind,
reason class), never a free-text or id-valued label.

### Metrics exporter (#1647)

`portfolio_utils.portfolio_db.metrics_exporter` turns the two shipped surfaces
into Prometheus text format (0.0.4). It reads only:

- the worker health file (`$SNAPTRADE_WORKER_STATE_DIR/health.json`, or
  `--health-file`), read-only, at most 64 KiB, known fields only; and
- with `--control`, the connector status (`ConnectorControl.status`, the call
  behind the wizard status route and `connector_cli status`). It reads the
  binding, consent and policy epoch, never a fact table. It needs
  `IMPORT_WIZARD_OWNER_ID` and the `PDP_PORTFOLIO_DB_*` settings, as the CLI
  does. `queued_jobs` and the last retrieval/publication timestamps are not
  exported: that call has no job queue and always reports `0`/`null`.

It does not import the SnapTrade adapter, makes no SnapTrade or brokerage
call, writes nothing and never enqueues a job.

Label keys allowed in code (anything else is refused with `LabelRefused`):
`source`, `provider`, `state`, `outcome`, `freshness`, `window`, `counter`,
`connection_state`, `reason`, `blocked_reason`. Each key has a closed enum
(`LABEL_ALLOWLIST` in the module). Before the enum check, every value is
refused if it looks like an email, an amount, an account number (four or more
digits), a symbol (any upper-case letter), a hex id or UUID, a path or URL, or
contains whitespace. The collectors map codes they do not know to `other`, so
a new reason code shows up as `other`, never as free text. Owner ids, binding
ids, secret references and timestamps are never labels; ages are exported as
values (`*_age_seconds`, `*_in_seconds`).

Run it on the host that holds the health file (the worker's state dir is
mode 700; run as the same user or inside the worker container):

```bash
# one exposition on stdout (manual check or a node_exporter textfile collector)
SNAPTRADE_WORKER_STATE_DIR=<state-dir> \
  python -m portfolio_utils.portfolio_db.metrics_exporter --once

# serve GET /metrics on loopback (default 127.0.0.1:9647); health file only
python -m portfolio_utils.portfolio_db.metrics_exporter --host 127.0.0.1 --port 9647

# add the connector status: run once per interval from a timer (systemd timer
# or cron) into a node_exporter textfile collector, never as a server
IMPORT_WIZARD_OWNER_ID=<owner-uuid> \
  python -m portfolio_utils.portfolio_db.metrics_exporter --control --once \
  > <textfile-dir>/snaptrade_control.prom.tmp \
  && mv <textfile-dir>/snaptrade_control.prom.tmp <textfile-dir>/snaptrade_control.prom
```

`--control` is refused in serve mode (`{"refused": "control_requires_once"}`,
exit 2) and there is no override flag. The status call uses the
`pdp_owner_control` credentials and takes `FOR SHARE` locks on every read; a
long-lived scrape target would hold those credentials for its whole life and
let any local scraper take those locks at will. Use `--control --once` on a
timer, as above. A read-only reader role for the status call is follow-up
#1666 (read-only `pdp_metrics_reader` role and non-locking status snapshot);
serve mode may accept `--control` once it uses that role.

`--host` accepts `localhost`, `127.0.0.0/8` and `::1` only; any other address
or host name (including `0.0.0.0`) is refused with `{"refused":
"bind_not_loopback"}` and exit 2 before a socket is opened. Ports below 1024
are refused (`port_invalid`). Only `/metrics` is served; request lines are not
logged. The server handles one request at a time (so at most one collection
runs at once) and drops a client that has not sent a complete request within
5 seconds, including one that trickles bytes; `SO_REUSEADDR` is off. A request
error is logged by exception class only, with no client address or traceback.
The health file is opened without following a symlink (where the platform
supports it) and read only if it is a regular file. A source that cannot be read reports
`snaptrade_exporter_source_up{source="..."} 0`; a database error is logged by
class name only. Exit codes: 0 ok, 2 refused, 1 failure.

## 8. Known gaps

| Id | Item | Status |
|---|---|---|
| G-1 | Recorded owner-approved rollback of account/resource active source pointers (rollback step 3) | Resolved by #1640: `/owner/pointer-rollback` and the `pointer_rollback` CLI (section 3, step 3). |
| G-2 | `migrate_auto_publish` and the auto-publish kill switch | Resolved: merged with #1578 (section 2, step 6; revoke route in section 4). |
| G-6 | As-of history after re-activating an older generation (pointer rollback, erasure restore) | Resolved by #1643: in-force intervals (section 2, step 9); erased periods answer `generation_erased`. |
| G-3 | Worker pause by the operator without the wizard (a CLI for the control plane) | Resolved by #1646: `python -m portfolio_utils.portfolio_db.connector_cli status\|pause\|resume\|disconnect` (section 3, step 1; section 4, step 3). Reconnect stays a wizard route. |
| G-4 | A metrics exporter with an enforced label allowlist | Resolved by #1647: `python -m portfolio_utils.portfolio_db.metrics_exporter` (section 7, "Metrics exporter"). Label keys and values are limited in code to the allowlist; it binds to loopback only. |
| G-5 | Drill coverage beyond positions snapshots and activities: balances, BofA flows, legacy compat tables | Resolved by #1648: the drill covers balances (CSV and SnapTrade, refusals while paused or disconnected), BofA flows (legacy `bank_transactions`, the only place BofA data lives; section 6) and every legacy table and compat view. Not covered: the `legacy_import` `csv_legacy` backfill path (legacy to canonical); it is not part of the drill. |
| G-7 | How a `connector_bindings` row is created | Documented by #1682: owner-run operator step (section 2, "Create the connector binding"). Enforced by the database since #1710 (section 2, row 17): a second binding per owner and provider, a non-`consent_required` initial state and a malformed `secret_ref` are refused on INSERT for every account; #1726 (row 19) also refuses a malformed `secret_ref` on UPDATE. Creation writes no `connector_lifecycle_events` row (known audit gap; only `created_at`). |

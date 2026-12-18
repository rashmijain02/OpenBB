# Design: as-of and as-known-at reads for activities (#1653)

Status: **Draft for owner review (revision 3, after two independent reviews).** Design only: no
DDL, code or grant is changed by this document. Parent epic #1540; gap from the acceptance matrix (#1586): AT-33 and
FR-054 are `partial` because the canonical read API refuses `as_of` on activities
(`readapi::activities_as_of_is_refused_not_answered_with_todays_revisions`). Builds on #1643
(`canonical_generation_intervals`), which already answers snapshot as-of reads.

Companion documents: [data-model.md](../gh-1540-m1-offline-contract/data-model.md) sections 3.6 (events) and 3.11
(publication, "In-force history"), [privileges.md](../gh-1540-m1-offline-contract/privileges.md). PRD references
(FR-031, FR-054, FR-059, AT-33, the "common query semantics" of the canonical API) are to the owner's local PRD,
which is not copied here.

All examples are synthetic: placeholder ids, invented amounts and dates. Code paths below are relative to
`openbb_platform/tools/portfolio_utils/portfolio_utils/portfolio_db/`.

## 1. What exists today

| Piece | Behaviour relevant here |
|---|---|
| `publish/activities.py` (FS-029) | One InnoDB transaction per batch: receipt, one `canonical_generations` row for resource `activities` (a *publication checkpoint*, `snapshot_id` NULL), appended `activity_revisions` (each with `generation_id` = that checkpoint), compare-and-set of `activities.effective_revision_id`, and `intervals.move(..., 'publish')`. One source per batch, and the publisher links only its own source; one revision per activity per batch (`duplicate_lineage_key`). Corrections append revision `n+1`; a cancellation is a correction with `lifecycle='cancelled'` and sets `activities.status='rejected'`; a later active correction reinstates. Header fields (class, dates, instrument) are immutable (`header_change_unsupported`). |
| Generation numbers | A publish locks the chain head (`publish/snapshots.py` `SQL_LOCK_CHAIN`: `ORDER BY generation_no DESC LIMIT 1 FOR UPDATE`, used by the activity publisher) and takes `head + 1`. The head is the newest **surviving** generation. |
| `activity_revisions` | Immutable (`trg_activity_revisions_bu`, from `migrate_facts.IMMUTABLE_TABLES`, refuses every update). Holds values, `valid_as_of`, `observed_at`, `content_sha256`, `supersedes_revision_id`, `generation_id`. **Does not store `lifecycle`**: it is only inside `content_sha256`. |
| `intervals.py` / `migrate_generation_intervals` (#1643) | Half-open `[in_force_from, in_force_to)` per chain `(owner, account, resource)`, written in the same transaction as every pointer move. A writer's start is clamped to the open interval's start (clock step back). Erasure clears `generation_id` (bounds and `generation_no` kept) and opens an `erasure_restore` interval. Backfill rows (`opened_by='backfill'`) fill history before each chain's first interval; every surviving generation's publish is a backfill event; erased periods the backfill cannot number have `generation_no` NULL. No uniqueness on `generation_no`. Intervals are never deleted (`BEFORE DELETE` refuses). Index `idx_..._from (owner_id, account_id, resource, in_force_from)`; the FK on `generation_id` gives an index on that column. |
| `publish/pointer_rollback.py` (#1640) | Refuses `activities` (`unsupported_resource`). The activities chain only moves by publish and erasure restore. |
| `erasure_mysql.py` (FS-039) | Deletes **every** SnapTrade activity generation (the chain head included), the revisions only SnapTrade links carried and activities with no other source, after clearing `generation_id` on their intervals. Refuses when a shared activity's *effective* revision is SnapTrade (`shared_activity_effective`), so erasure never moves an effective pointer. Because the head can be deleted, **the next publish reuses the erased head's number** while the erased interval keeps that `generation_no`: generation numbers are *not* monotonic in in-force time. |
| `read_api/service.py` + `repository.py` | Snapshot `as_of` = the generation in force at that instant (interval pick `ORDER BY in_force_from DESC, id DESC LIMIT 1` among `from <= T < to`); erased pick answers `miss` + `generation_erased`; `newer_published` (newer-numbered generations with `published_at <= T`) drives `rolled_back`. Activities without `as_of`: effective revisions of `status='effective'` activities, keyset `(trade_date, id)`, page pin = generation id + a digest of the effective revision set. Activities with `as_of`: `InvalidRequest`. |
| Legacy import | Writes activities with `status='staged'`, revision 1 with `generation_id` NULL. Never served (not published). |

## 2. The two time axes

| Axis | Columns | Meaning | Query parameter |
|---|---|---|---|
| **Business (valid) time** | `activities.trade_date` (DATE, the axis); `settle_date`, `trade_at` (metadata) | When the economic event happened. Immutable per activity (header). | `as_of` (its calendar date, see 3.1), `start_date` / `end_date` (existing, inclusive) |
| **Knowledge (transaction) time** | `canonical_generation_intervals.in_force_from` of the interval(s) of `activity_revisions.generation_id` | When the canonical store *published* a revision, i.e. when readers could first see it. | `as_known_at` (new), and the knowledge part of `as_of` |

Decisions:

- **D1. Knowledge time is the interval timeline, never `published_at`, `observed_at`, `valid_as_of` or
  `generation_no`.** `observed_at` is when the source was fetched (an approved row may publish hours later);
  `valid_as_of` is the source's as-of; `published_at` is the publisher's wall clock, which can be earlier than the
  interval start after a clock step back (the interval is clamped forward, `published_at` is not); `generation_no` is
  reused after a head erasure (section 1). Snapshot as-of reads already use the intervals; activities use the same
  source of truth so the two never disagree about "what was in force at K".
- **D2. Business time is day-granular on `trade_date`.** `trade_at` exists only for some rows and has mixed
  precision; using it would make "occurred by T" depend on `time_precision`. `settle_date` is not a filter axis in
  this design (owner question Q4).
- **D3. A generation is known at K** iff it has an interval of the chain that starts at or before K:
  `known(g, K) := EXISTS (interval i WHERE i.generation_id = g AND i.in_force_from <= K)`.
  A revision is known at K iff its generation belongs to the same chain and is known at K. This holds because
  every surviving activities generation has the interval its publish opened (or the backfill wrote for that publish),
  starting when it became visible; erasure restore intervals only ever reopen a generation *later*. An erased
  generation's revisions are gone, so they need no rule. Generation numbers play no part, so number reuse after an
  erasure cannot make a later publish look known earlier.
  - **Invariant check.** A surviving generation of the chain with no interval at all (history not yet backfilled)
    would silently be "never known". Step 3 counts them; any such generation makes the request `history_unavailable`.
- **D4. The revision of an activity at K** is the known revision with the highest `revision_no` (the publisher
  appends `n+1`, so revision order is publish order). Its `lifecycle` decides inclusion: `cancelled` means the
  activity was rejected at K and is not returned.

## 3. Read semantics

### 3.1 Parameters

`GET /api/v1/portfolio/accounts/{account_id}/activities` gains `as_known_at` (timezone-qualified ISO 8601 instant,
same parsing and errors as `as_of`). Definitions, with `T = as_of`, `K = as_known_at`:

- `D(T)` = the calendar date of `T` **in the offset the caller supplied** (`2026-01-31T23:30:00-05:00` gives
  `2026-01-31`). No stored zone is needed and the caller's intent is preserved. The cursor scope records both the
  UTC instant and `D(T)`. Whether the account's or exchange's zone should be used instead is owner question Q8.
- Effective business bounds: `lo = start_date`, `hi = min(end_date, D(T))` (missing bounds open).

| Request | Knowledge cut | Business cut | Answer |
|---|---|---|---|
| neither | current (effective pointer) | `start_date..end_date` | Unchanged from today (effective revisions, `status='effective'`). |
| `as_of=T` | `K := T` | `trade_date <= D(T)` | "The account's activity history as it stood at T": events that occurred by T, at the revision known at T. |
| `as_known_at=K` | K | `start_date..end_date` only | Every activity known at K (any trade date, including future-dated ones), at the revision known at K. |
| both | K | `trade_date <= D(T)` | Events by `D(T)` as known at K. K may be earlier or later than T; no ordering constraint (K < T answers "what we knew at K about the period up to T"). |

Snapshot resources: `as_known_at` on positions or balances is refused (`InvalidRequest`) in this design; their
`as_of` keeps its #1643 meaning, which is already a knowledge cut (owner question Q3).

**Future instants (asymmetry, Q8).** Because `as_of` alone sets `K := T`, a slightly-future `as_of` is refused on
activities by the future-K rule (3.2 step 1), while the same `as_of` on positions or balances is accepted today (it
picks the open interval). This design keeps the refusal for activities (a future cut is not reproducible) and states
the asymmetry in the API description. Alternative for Q8: when only `as_of` is given and `T > reader_now`, clamp
`K := reader_now` (business cut still `D(T)`) and answer with `as_known_at_unsettled`; an explicit future
`as_known_at` stays refused either way.

### 3.2 Resolution at K (steps, all in the request's consistent-snapshot transaction)

1. **Validate.** `K` timezone-qualified and representable. `K` later than the reader's clock is refused
   (`InvalidRequest`, "as_known_at is in the future"; for `as_of` alone, "as_of is in the future for activities").
2. **Pick** the interval in force at K with the existing `generation_as_of` query (resource `activities`).
   - No interval at or before K: `miss` (data and coverage null). Covers "before the chain's first interval",
     including chains whose history the backfill has not filled yet.
   - Pick erased (`generation_id` NULL): `miss` + warning `generation_erased`, data null (parity with snapshots;
     owner question Q1).
3. **Horizon** (SQL 5.1): the interval count `c(K)` and erased count `e(K)` of the chain at `in_force_from <= K`,
   the count `u` of the chain's surviving generations with no interval, and the flag `p` "erased before intervals"
   (3.5). `u > 0` gives `history_unavailable` (below): the backfill of #1643 has not run for this chain (or dropped a
   zero-length interval, 3.5), and generations without an interval would otherwise be silently unknown. `p = 1`
   forces `erased_revisions_omitted` on every resolved answer and forbids `verified-empty` (3.5).
4. **Page** (SQL 5.2): activities of the account in the business bounds whose revision at K (D4) exists, is not
   cancelled, and is not possibly superseded by an erased revision (3.4), keyset `(trade_date, id)`.
5. **Envelope.** `meta.as_of` (UTC instant or null), `meta.as_known_at` (UTC instant), `meta.business_date`
   (`D(T)` or null), `meta.generation` = the picked generation (its `in_force_from` / `in_force_to`),
   `meta.coverage` null (activity checkpoints carry no completeness), `pagination.generation_id` = picked id.
   Each row carries the revision's `revision_no`, `valid_as_of`, `observed_at` as today.

**`history_unavailable`** (HTTP 409, "as-known-at history is not complete for this cut"): one scope everywhere in
this design, **the whole request**. The request (one page) returns no data and no partial page; nothing is cached or
remembered, so another request (another K, business window or cursor) is evaluated on its own. Triggers: `u > 0`
(step 3), a picked revision without a recorded lifecycle (4.1), an unexplained revision gap on a returned row (3.4).

`cache_state` of a resolved read: `hit`; `verified-empty` only when the page is the first, empty, has no business
cut at all (neither `as_of` nor dates), `e(K) = 0` **and** `p = 0`. Never `stale` (historical reads have no freshness
reference, as for snapshot `as_of`). Warnings: `erased_revisions_omitted` when `e(K) > 0` or `p = 1` ("revisions
published by as_known_at were erased since; they are not served"); `as_known_at_unsettled` when `K` is within the settle horizon
`H` of the reader's clock (3.6).

**`rolled_back` / `newer_published` do not apply to activities.** No rollback exists for the chain, and the snapshot
rule (`newer_published` counts newer-numbered generations with `published_at <= K`) is wrong here twice: after a
clock step back a generation has `published_at <= K` while its interval starts after K (8, A9), and after number
reuse "newer-numbered" means nothing (D1). The activities path ignores `newer_published` entirely; it is neither a
warning nor an integrity failure. No interval-based replacement is needed: the pick is by definition the interval
with the latest start at or before K.

### 3.3 Corrections, cancellations, reversals

- A **correction** published in generation `g` changes the answer only for `K >= in_force_from(g)` (its first
  interval). Earlier cuts keep the previous revision: no later correction changes a reproducible report (FR-059).
- A **cancellation** (revision with `lifecycle='cancelled'`) removes the activity from cuts at or after its
  generation's start; earlier cuts still return the prior active revision. A later active correction (reinstatement)
  brings it back from that correction's generation on.
- A broker **reversal** booked as a separate activity is just another activity with its own `trade_date`: a business
  cut between the two dates returns the original but not the reversal, which is correct for "as it stood then".
- `activities.status` is **not** read for as-known-at: it is current state only. Inclusion comes from the revision's
  lifecycle (section 4.1). Consequence: any future writer that changes `activities.status` without appending a
  revision would make the current read and an as-known-at read at "now" disagree; acceptance A12 guards this.

### 3.4 Erasure

Erasure deletes SnapTrade generations and their revisions and clears `generation_id` on their intervals.

- **Erased pick** (K inside an erased period): `miss` + `generation_erased` (step 2).
- **Non-erased pick with erased history** (`e(K) > 0`): surviving revisions known at K are served with warning
  `erased_revisions_omitted`. Erased activities simply do not appear.
- **Number reuse.** The next publish after a head erasure reuses the erased number (section 1). D3 does not read
  numbers, so a later publish is known only from its own interval start (worked example step 7, A23).
- **No stand-in revision.** A shared activity can lose a SnapTrade revision in the middle of its chain (the
  effective one, the highest, is never erased). Let `r` be the revision at K (D4) and `n` the next *surviving*
  revision above it. If `n.revision_no > r.revision_no + 1`, the missing revisions were published after `r` and
  no later than `n`, i.e. by generations whose first interval started in `[start(gen(r)), start(gen(n))]`; they
  could have been known at K only if that start is `<= K`. The activity is therefore **omitted** at K iff an erased
  interval of the chain (`generation_id` NULL) starts in `[start(gen(r)), min(K, start(gen(n)))]` (inclusive,
  conservative on ties). Otherwise `r` is served: the missing revision was published after K and cannot stand in.
  Any omission implies such an erased interval with start `<= K`, so `e(K) > 0` and `erased_revisions_omitted` is
  always on the response: **an activity is never omitted silently.** Revision numbers are contiguous otherwise
  (the publisher appends `n+1`; legacy rows are revision 1), so a gap means erasure.
- **Unexplained gap: fail closed.** If there is a gap but **no** erased interval of the chain starts anywhere in
  `[start(gen(r)), start(gen(n))]`, the erasure that made the gap left no interval trace (it ran before #1643, 3.5),
  so it is unknown whether the missing revision was known at K. Serving `r` could let it stand in for erased data;
  omitting it would be silent. The request answers `history_unavailable`. SQL 5.2 returns such rows with
  `unexplained_gap = 1` instead of filtering them, and the service refuses the request when any returned row has it.
  - Today's writers cannot produce a shared activity with a SnapTrade-only middle revision (the publisher links only
    its own source), so this rule is defensive; it matters once a writer links a second source.
- **Erasure restore** interval (`opened_by='erasure_restore'`): an ordinary non-erased pick; the generation it
  reopens was already known from its first interval, so the surviving set is the same.

### 3.5 Backfilled intervals

- Backfilled intervals are read exactly like written ones.
- Known backfill approximations (data-model 3.11) carry over: a restore followed by a later publish reads as erased up
  to that event (step 2 answers `miss` + `generation_erased` there); a restore dated at the owner's first tombstone may
  move the boundary of an erased period. For activities the surviving set is unaffected either way, only whether a
  period answers `miss`.
- **Erasures before #1643 leave no trace in the intervals.** Example: g1 (CSV) at `t1`, g2 (SnapTrade) at `t2`; a
  pre-#1643 erasure at `E` deletes g2 and `_restore_effective` makes g1 effective again (`superseded_at` NULL). The
  #1643 backfill (`plan_chain`) then writes g1 `[t1, open)` and no erased interval. At K in `[t2, E)` SnapTrade
  activities were known, yet they are absent with `e(K) = 0`: without a further rule the answer would be silently
  short, possibly `verified-empty`, and a shared activity's revision gap would serve the older revision silently.
  Rule (default): the flag `p` is 1 when the owner has any `erasure_tombstones` row with `erased_at` earlier than the
  start of the chain's first interval with `opened_by <> 'backfill'` (any tombstone if the chain has only backfill
  intervals). With `p = 1`, every resolved answer at a K at or after the chain's first interval carries
  `erased_revisions_omitted` and is never `verified-empty`; revision gaps with no erased interval are already
  `history_unavailable` (3.4). Rationale: the surviving rows are correct and labelled incomplete, and the only case
  that could serve a wrong revision fails closed. Alternative (Q6): `history_unavailable` for every K at or after the
  chain's first interval while `p = 1`, which makes as-known-at unusable for such an owner until an owner-approved
  repair.
- **Equal `published_at` in the backfill.** `plan_chain` keeps only intervals with `end > start`
  (`migrate_generation_intervals.py`), so two pre-#1643 generations of one chain with the same `published_at` leave
  one of them with no interval: `u > 0`, and that chain answers `history_unavailable` permanently. I1 changes
  `plan_chain` to keep zero-length intervals for `activities` chains (they read like the same-microsecond case in
  section 8). If the #1643 backfill is already closed on the live database, such chains stay `history_unavailable`
  and need an owner decision (Q6).
- Until the backfill runs, cuts before a chain's first interval are `miss`, and cuts after it are
  `history_unavailable` when the chain has surviving generations without an interval (step 3). Never today's
  revisions, never a silently short set.

### 3.6 Settled cuts and reproducibility

A publish stamps its interval start before it commits. A read at K close to "now" can run before a transaction that
will commit with `in_force_from <= K`; repeating the read after that commit returns more rows. Reads are therefore
reproducible only for **settled** cuts: `K <= reader_now - H`. Proposal: `H = 5 minutes` (far above the publisher's
transaction time and lock waits, configurable in `ReadApiSettings`). Unsettled cuts are answered with the warning
`as_known_at_unsettled`; they are still page-stable (section 6). The clamp in `intervals.move` only ever moves a start
*later*, so it cannot un-settle a settled cut.

## 4. Schema changes

### 4.1 Revision lifecycle (required)

The cancellation state of a non-effective revision is not stored anywhere readable: `activities.status` reflects only
the current effective revision, and FS-027 decisions identify cancellations only for source cancellations (an owner
approval of a cancelled revision is a plain `accepted`). Without it D4 cannot exclude an activity that was cancelled
at K and reinstated later. Two storage options; the owner chooses (Q5). Both share the backfill rule, the gate and
the read rule.

**Option B (recommended): insert-only side table `activity_revision_lifecycles`.**

- Table `(owner_id, revision_id PK, lifecycle ENUM('active','cancelled') NOT NULL, recorded_by
  ENUM('publisher','backfill') NOT NULL, recorded_at)`, owner-scoped FK to `activity_revisions`. Added to
  `IMMUTABLE_TABLES` (refuse every UPDATE). `BEFORE INSERT`: the revision must have non-NULL `generation_id`;
  `cancelled` needs `supersedes_revision_id`; a `backfill` row needs the gate below; a `publisher` row must pass
  three checks that tie it to state the publisher has already committed in the same transaction:
  1. the revision belongs to the chain's newest generation by number (holds under number reuse: the new generation
     is the head);
  2. the revision is its activity's `effective_revision_id` (so it is inserted **after** the pointer
     compare-and-set; a created activity points at its revision 1 from its insert);
  3. the lifecycle matches the status the publisher set (`publish/activities.py`, `SQL_SET_EFFECTIVE`:
     `ROW_CANCELLED` sets `rejected`, everything else `effective`): `cancelled` iff `activities.status =
     'rejected'`, `active` iff `status = 'effective'`.
  So a role holding INSERT cannot record a lifecycle for an older revision, or one that contradicts the status
  the same transaction wrote; only the gated, hash-verified backfill records lifecycles of older revisions.
- Publisher inserts one row per new revision in the same transaction, after the pointer compare-and-set (INSERT grant
  for `pdp_publisher`; the trigger reads `activities (id, owner_id, effective_revision_id, status)` and
  `canonical_generations (id, owner_id, account_id, resource, generation_no)` as its definer, column SELECTs for
  `pdp_migrator`).
- Erasure deletes the side rows of the revisions it deletes, before them (new entry in the `erasure_mysql.py` delete
  list and plan, DELETE for `pdp_eraser`, an erasure guard in the `migrate_erasure_hardening` style).
- Cost: one PK join (`LEFT JOIN ... ON l.revision_id = r.id`) in 5.2, one table in the erasure plan. No UPDATE grant
  on the evidence table, no trigger swap, `activity_revisions` stays absolutely immutable. A publisher that forgets
  the row is caught at read time (missing row = `history_unavailable`), not at insert time.
- Apply order: dry run, `--emit-grants=roles`, `--apply` (side table, its triggers, gate tables),
  `--emit-grants=tables`, **deploy the publisher and the eraser together**, stop every old writer, `--backfill`
  (counts), `--backfill --apply`, `--emit-revokes`. The backfill covers every published revision without a row, so
  revisions an old publisher wrote between `--apply` and the deploy are covered too.

**Option A: column `activity_revisions.lifecycle` with a narrowed immutability trigger.**

- `ALTER TABLE activity_revisions ADD COLUMN lifecycle ENUM('active','cancelled') NULL` (NULL = not yet recorded).
  `ALTER` is DDL; no trigger fires. The publisher writes it on every new revision (`REVISION_COLUMNS`; hash
  unchanged).
- New `BEFORE INSERT` trigger `trg_activity_revisions_lifecycle_bi`: non-NULL `generation_id` needs non-NULL
  `lifecycle`; `cancelled` needs `supersedes_revision_id`.
- **Trigger swap, never unguarded.** `_migrate.py` only creates *missing* triggers, so the narrowed trigger gets a new
  name, as in `migrate_erasure_hardening` (`_v2` guards created first, `_drop_old_guards` after): create
  `trg_activity_revisions_bu_v2` (refuses every update except `lifecycle` NULL -> value with every other column
  unchanged, under the gate below), then `DROP TRIGGER IF EXISTS trg_activity_revisions_bu`. MySQL runs both
  `BEFORE UPDATE` triggers while both exist, so the table refuses every update until the drop. A later re-run of
  `migrate_facts` would recreate the old refuse-all trigger; that is fail-closed (it only blocks the backfill again).
- Apply order (binding, as #1643): dry run, `--emit-grants=roles`, `--apply` (column, gate tables,
  `trg_activity_revisions_bu_v2`, drop of the old trigger, `trg_activity_revisions_lifecycle_bi`),
  `--emit-grants=tables`, deploy the publisher that writes `lifecycle`, `--backfill` (counts),
  `--backfill --apply`, `--emit-revokes`. The INSERT trigger is created **before** the deploy so that no published
  revision with NULL lifecycle can be written after `--apply`: between `--apply` and the deploy the old publisher's
  inserts are refused (publishes pause, fail closed, no wrong data), and the set of NULL rows the backfill must
  prove is frozen at `--apply`. Before `--apply` the new publisher fails closed (unknown column).
- Cost: UPDATE grant on an evidence table and an amended immutability trigger; no join.

**Recommendation: Option B.** Both are fail-closed and equally testable; B keeps the "committed evidence is never
updated" rule of `activity_revisions` without exception and reuses the plain insert-gate pattern of #1643, for one
PK join at personal scale. A is preferable only if the owner wants the lifecycle enforced at revision insert time.

**Backfill (both options), hash-verified.** `content_sha256` covers publisher version, header, `valid_as_of`, type,
amounts, currency, description and lifecycle, all stored. The migration pins the tuple of every historical
`PUBLISHER_VERSION` of `publish/activities.py` (today only `portfolio-db-activity-publisher/1`; a test fails if the
current constant is missing from the tuple). For each published revision without a recorded lifecycle it recomputes
the hash for every (version, lifecycle) pair; it records the lifecycle iff the matching pairs all name **one**
lifecycle. No match, or matches for both, is `lifecycle_unprovable`: that revision stays unrecorded, every request
whose page picks it is `history_unavailable` (3.2), and the backfill reports the count (no values). Legacy revisions
(`generation_id` NULL) are never recorded; they are never known (D3).

**Backfill gate (both options).** Same pattern as #1643: a session table `activity_lifecycle_backfill_sessions`
(`connection_id`, `opened_at`, `closed_at`) that **only `pdp_migrator`** may INSERT into, opened with
`CONNECTION_ID()` at the start of each account's transaction and closed before the commit (so an open session is never
visible to another connection; a `BEFORE UPDATE` trigger lets a session close once), and a one-row closed flag
`activity_lifecycle_backfill_closed` set by `--emit-revokes` (UPDATE and DELETE refused). The backfill write (A: the
narrowed UPDATE; B: a `backfill` row) needs an open session of the **calling** connection and no closed flag.

**Read rule.** A picked revision without a recorded lifecycle (A: NULL column; B: no side row) fails the request
closed with `history_unavailable` (3.2), never a guess.

### 4.2 Nothing else

- No new column on intervals, generations or activities, and no change to how publishers number generations
  (follow-up note in section 13).
- Indexes used by the page query: `idx_activities_account_trade_date (account_id, trade_date)` (InnoDB appends the PK
  `id`, so it orders `(trade_date, id)`), `uq_activity_revisions (activity_id, revision_no)` for the per-activity
  probes, the intervals' FK index on `generation_id` for `known(...)` and the first-start lookups,
  `idx_canonical_generation_intervals_from` for 5.1 and the erased-interval probe, `canonical_generations` PK. No new
  index is required at personal scale. If EXPLAIN on the live schema (A18) shows a revision scan per probe, add
  `INDEX (activity_id, generation_id)` on `activity_revisions` in the same migration.

## 5. SQL shape

Every statement is parameterised and filters every table on `owner_id = %s`, like the existing `QUERIES`. Resource is a
parameter (`'activities'`). Shown with Option B; for Option A replace `l.lifecycle` by `r.lifecycle` and drop the
join.

### 5.1 Horizon at K

```sql
SELECT COUNT(*)                                   AS intervals,
       COALESCE(SUM(i.generation_id IS NULL), 0)  AS erased
FROM canonical_generation_intervals i
WHERE i.owner_id = %s AND i.account_id = %s AND i.resource = %s
  AND i.in_force_from <= %s;                       -- K

SELECT COUNT(*) AS unplaced                         -- u: surviving generations with no interval
FROM canonical_generations g
WHERE g.owner_id = %s AND g.account_id = %s AND g.resource = %s
  AND NOT EXISTS (SELECT 1 FROM canonical_generation_intervals i
                  WHERE i.owner_id = %s AND i.owner_id = g.owner_id AND i.generation_id = g.id);

SELECT EXISTS (                                     -- p: an erasure before the chain's first written interval
  SELECT 1 FROM erasure_tombstones t
  WHERE t.owner_id = %s
    AND NOT EXISTS (SELECT 1 FROM canonical_generation_intervals w
                    WHERE w.owner_id = %s AND w.account_id = %s AND w.resource = %s
                      AND w.opened_by <> 'backfill' AND w.in_force_from <= t.erased_at)) AS erased_before;
```

(`p` is evaluated only when the chain has at least one interval; otherwise step 2 already answers `miss`.)

The pick uses the existing `generation_as_of` statement unchanged (its `newer_published` column is ignored, 3.2).

### 5.2 One page at K

`KNOWN(x)` abbreviates `EXISTS (SELECT 1 FROM canonical_generation_intervals ki WHERE ki.owner_id = %s AND
ki.generation_id = x.generation_id AND ki.in_force_from <= %s)` (K), and `START(x)` abbreviates
`(SELECT MIN(si.in_force_from) FROM canonical_generation_intervals si WHERE si.owner_id = %s AND si.generation_id =
x.generation_id)`.

```sql
SELECT a.id, a.activity_class, a.trade_date, a.trade_at, a.time_precision, a.settle_date,
       a.instrument_id, r.revision_no, r.valid_as_of, r.observed_at, r.original_type,
       <vstate columns of r>, r.currency, r.description, l.lifecycle,
       EXISTS (                                              -- 3.4: gap with no erased interval at all
         SELECT 1 FROM activity_revisions n
         WHERE n.owner_id = %s AND n.activity_id = a.id
           AND n.revision_no = (SELECT MIN(r6.revision_no) FROM activity_revisions r6
                                WHERE r6.owner_id = %s AND r6.activity_id = a.id
                                  AND r6.revision_no > r.revision_no)
           AND n.revision_no > r.revision_no + 1
           AND NOT EXISTS (SELECT 1 FROM canonical_generation_intervals x
                           WHERE x.owner_id = %s AND x.account_id = a.account_id AND x.resource = %s
                             AND x.generation_id IS NULL
                             AND x.in_force_from >= START(r)
                             AND x.in_force_from <= START(n))) AS unexplained_gap
FROM activities a
JOIN activity_revisions r
  ON r.owner_id = %s AND r.owner_id = a.owner_id AND r.activity_id = a.id
JOIN canonical_generations g                                 -- r's generation is of this chain
  ON g.owner_id = %s AND g.owner_id = r.owner_id AND g.id = r.generation_id
 AND g.account_id = a.account_id AND g.resource = %s
LEFT JOIN activity_revision_lifecycles l
  ON l.owner_id = %s AND l.owner_id = r.owner_id AND l.revision_id = r.id
WHERE a.owner_id = %s AND a.account_id = %s
  AND a.trade_date >= %s AND a.trade_date <= %s              -- lo, hi (3.1)
  AND (a.trade_date, a.id) > (%s, %s)                        -- keyset
  AND KNOWN(r)                                               -- D3
  -- D4: r is the newest revision known at K
  AND NOT EXISTS (
        SELECT 1 FROM activity_revisions r2
        WHERE r2.owner_id = %s AND r2.activity_id = a.id
          AND r2.revision_no > r.revision_no AND KNOWN(r2))
  -- 3.4: omit iff an erased revision between r and the next survivor n may have been known at K
  AND NOT EXISTS (
        SELECT 1 FROM activity_revisions n
        WHERE n.owner_id = %s AND n.activity_id = a.id
          AND n.revision_no = (SELECT MIN(r5.revision_no) FROM activity_revisions r5
                               WHERE r5.owner_id = %s AND r5.activity_id = a.id
                                 AND r5.revision_no > r.revision_no)
          AND n.revision_no > r.revision_no + 1
          AND EXISTS (SELECT 1 FROM canonical_generation_intervals x
                      WHERE x.owner_id = %s AND x.account_id = a.account_id AND x.resource = %s
                        AND x.generation_id IS NULL
                        AND x.in_force_from >= START(r)
                        AND x.in_force_from <= LEAST(%s, START(n))))   -- K
  -- D4: cancelled at K is not returned; a missing lifecycle is returned and fails closed in the service.
  -- A cancelled pick whose gap must refuse the request (unexplained, or any gap when p = 1, R2) is
  -- returned too, so the service refuses it instead of answering hit with the activity absent.
  AND (l.lifecycle IS NULL OR l.lifecycle = 'active'
       OR (n.revision_no > r.revision_no + 1 AND (%s = 1   -- p (5.1); n as in the 3.4 omission test
                                OR <unexplained_gap, as in the select list>)))
ORDER BY a.trade_date, a.id
LIMIT %s;                                                    -- limit + 1
```

Notes:

- `unexplained_gap = 1` on any returned row makes the service answer `history_unavailable` (3.4). Such a gap can only
  come from a pre-#1643 erasure, so `p = 1` for that chain as well.
- `a.status` is deliberately absent (3.3). Legacy staged activities never match (their revision has no generation).
- Activities created after K are scanned and rejected by `KNOWN(r)`; the cost is bounded by the business window.
  Acceptance A18 sets a budget.
- The current (no-cut) query is unchanged.

## 6. Pagination stability

- Cursor scope (the string `codec.encode_cursor` binds) becomes
  `resource|account|as_of_utc|business_date|as_known_at_utc|start|end`. Cursors issued before the change have a
  different scope and are refused as `InvalidCursor` (they live for one paging session; acceptable).
- Pin of an as-known-at page: `k:{picked_generation_id}:{c(K)}:{e(K)}:{p}` (`p` can flip only when a new tombstone
  lands on a chain whose intervals are all backfill rows). Derivation under D3: the known set at K is
  the set of generations referenced by an interval with `in_force_from <= K`. Intervals are never deleted, so that set
  changes only if an interval with start `<= K` is inserted or has its `generation_id` cleared. For a settled K this
  happens only by
  - an erasure: clears `generation_id` (`e(K)` changes) or deletes the picked generation (the pick changes);
  - a backfill row before the chain's first interval (`c(K)` changes);
  - an unsettled publish committing with start `<= K` (`c(K)` changes; the pick changes too).
  Closing an interval (`in_force_to`) does not change the known set; it changes the pick only together with a new
  interval at `<= K`. Each change alters the pin, and the next page is refused with `generation_changed`, never mixed.
  A publish after K never changes the pin, whatever number it reuses, so paging a historical cut is not disturbed by
  ongoing syncs (unlike the current read, whose pin includes the live watermark). The former `N(K)` component is
  dropped: it is not meaningful under number reuse.
- A lifecycle recorded by the backfill between two pages cannot mix data either: a request whose page touched an
  unrecorded lifecycle was refused (`history_unavailable`) rather than served.
- The keyset `(trade_date, id)` is unique and immutable (header fields never change), so no row is repeated or skipped
  inside one pin.
- The current-read pin (generation id + effective-revision watermark) is unchanged.

## 7. Privileges

- `pdp_reader` already has table-level SELECT on `activities`, `activity_revisions`, `canonical_generations` and
  `canonical_generation_intervals`. New for both options: column SELECT `erasure_tombstones (owner_id, erased_at)`
  for the flag `p` (3.5; times only, never `erased_counts`). Option A: the new column is covered. Option B: SELECT on
  `activity_revision_lifecycles`.
- `pdp_publisher`: A: nothing new (INSERT on `activity_revisions`). B: INSERT on the side table.
- `pdp_eraser`: A: unchanged (it deletes revisions, never updates them). B: DELETE on the side table.
- `pdp_migrator`: ALTER and TRIGGER (existing); column SELECTs its triggers read as definer; for the backfill only,
  INSERT and column UPDATE `(closed_at)` on the session table, SELECT on both gate tables, column SELECT on the hashed
  columns of `activity_revisions` and `activities` (header), and A: column UPDATE `(lifecycle)` on
  `activity_revisions`, or B: INSERT on the side table. All backfill-only grants are revoked by the required
  `--emit-revokes` step, which first sets the closed flag. No DELETE, no table UPDATE, no `*.*`. No writer role gets
  any grant on the gate tables.
- privileges.md gets a "Activity revision lifecycle (#1653)" section in the same style as "Generation in-force
  intervals".

## 8. Edge cases

| Case | Behaviour |
|---|---|
| **Clock step back at publish** (stamp `s2` earlier than the open interval's start `s1`) | Interval of the new generation starts at `s1` (clamped), `published_at = s2`. For `s2 <= K < s1` the new revisions are *not* known (D1) and the read is a normal `hit` (no `newer_published` failure, 3.2): the same answer as the snapshot pick. |
| **Generation number reused after a head erasure** | The new publish is known only from its own interval start; cuts between the erasure and that start are unchanged (section 9 step 7). |
| **Same-microsecond close/open** (two publishes stamped `t`, or a clamp to the same start) | Intervals `g2 [t, t)` and `g3 [t, ...)`. At `K = t` both generations have an interval starting at `t`, so both are known and the pick is `g3`; `g2`'s revisions are included, which is correct because `g2` committed before `g3`. For `K < t` neither. `g2` alone is never observable, as for snapshots. |
| **K inside an erased period** | `miss` + `generation_erased`, data null (Q1). |
| **K after an erasure, outside erased periods** | Surviving revisions known at K + `erased_revisions_omitted`. |
| **Shared activity lost a middle revision** | Omitted at K only if an erased interval starts between its revision's start and `min(K, next survivor's start)`; then `e(K) > 0` and the warning is present (3.4). Otherwise the earlier revision is served. |
| **K before the chain's first interval** (new account, or history not yet backfilled) | `miss`. |
| **Surviving generation without an interval** (backfill not run, or two pre-#1643 generations with equal `published_at`) | `history_unavailable` (409, 3.5). |
| **Erasure before #1643** (tombstone before the chain's first written interval) | Every resolved answer carries `erased_revisions_omitted`, never `verified-empty`; a revision gap with no erased interval is `history_unavailable` (3.4, 3.5; alternative in Q6). |
| **Future K** (explicit, or via `as_of` alone) | `InvalidRequest` (asymmetry with snapshot `as_of`, Q8). |
| **K within `H` of now** | Answered, warning `as_known_at_unsettled`, page-stable via the pin. |
| **Reader clock behind the DB stamps** | A K accepted as "not future" may lie after the newest interval start; the answer equals the current set at that moment and is flagged unsettled. No wrong data, only the warning. |
| **Cancelled then reinstated** | Excluded between the cancellation's start and the reinstatement's start; included before and after. |
| **Picked revision without recorded lifecycle** | `history_unavailable` (409), whole request; no partial page. |
| **Business cut excludes every row** | `hit` with `[]` (a date cut never proves completeness), never `verified-empty`. |
| **`as_known_at` on positions/balances** | `InvalidRequest` (Q3). |
| **Account kind without activities** | Every kind supports activities (`SUPPORTED_KINDS`); `unsupported` is unchanged for other resources. |
| **Owner predicate** | Every table in 5.1/5.2 filtered on `owner_id`; foreign or unknown account is `not found` as today. |

## 9. Worked example (synthetic)

Account `A` (placeholder id), source `csv_import` (C) and `snaptrade` (S). Instants are UTC. `gN` has
`generation_no` N, except g6.

| Step | Instant | Generation | Content |
|---|---|---|---|
| 1 | `t1` 2026-02-01T10:00Z | g1 (C) | X r1: BUY 10 @ 100.00, trade 2026-01-05; Y r1: DIV 5.00, trade 2026-01-20 |
| 2 | `t2` 2026-02-02T10:00Z | g2 (C) | X r2: units corrected to 12 |
| 3 | `t3` 2026-02-03T10:00Z | g3 (S) | Z r1: SELL 3, trade 2026-01-28 |
| 4 | `t4` 2026-02-04T10:00Z | g4 (C) | Y r2: cancelled |
| 5 | `t5` 2026-02-05T10:00Z | g5 (S) | Z r2: units corrected to 4 |
| 6 | `E` 2026-02-06T10:00Z | erasure of S | g3, g5, Z deleted; g4 restored |
| 7 | `t7` 2026-02-07T10:00Z | g6 (C), **`generation_no` 5** (head is g4 after the erasure, so `4 + 1`) | X r3: units corrected to 15 |

Intervals after step 7: g1 `[t1,t2)`, g2 `[t2,t3)`, erased(no 3) `[t3,t4)`, g4 `[t4,t5)`, erased(no 5) `[t5,E)`,
g4 `[E,t7)` (`erasure_restore`), g6(no 5) `[t7,-)`. Two intervals now carry number 5.

| `as_known_at` | Before step 6 | After step 6 | After step 7 |
|---|---|---|---|
| `< t1` | `miss` | `miss` | `miss` |
| `[t1, t2)` | X r1, Y r1 | same | same |
| `[t2, t3)` | X r2, Y r1 | same | same |
| `[t3, t4)` | X r2, Y r1, Z r1 | `miss` + `generation_erased` | same as after step 6 |
| `[t4, t5)` | X r2, Z r1 | X r2 + `erased_revisions_omitted` | same as after step 6 |
| `[t5, E)` | X r2, Z r2 | `miss` + `generation_erased` | same as after step 6 |
| `[E, t7)` | n/a | X r2 + `erased_revisions_omitted` | X r2 + `erased_revisions_omitted` (**not** X r3: g6 is not known before `t7`, although an interval numbered 5 starts at `t5`) |
| `>= t7` | n/a | n/a | X r3 + `erased_revisions_omitted` |

Business cuts (answers after step 7 unless stated):

- `as_of=2026-01-25T12:00:00-05:00, as_known_at=t2+1s`: `D(T)` 2026-01-25, K in `[t2,t3)`: X r2 and Y r1.
- `as_of=2026-01-25T12:00:00-05:00` alone: `K := T` = 2026-01-25T17:00Z, before `t1`: `miss`.
- `as_of=2026-02-04T12:00:00-05:00` alone: `K := T` = 2026-02-04T17:00Z in `[t4,t5)`, `D(T)` 2026-02-04. Before
  step 6: X r2 and Z r1 (Y cancelled at K). After step 6 or 7: X r2 + `erased_revisions_omitted`.

## 10. Acceptance (testable)

Unit tests use the fake repository and SQL-text assertions; live tests use a throwaway schema with temp HOME and dead
`DB_*` / `MYSQL_*` (repo rule), synthetic rows only.

- **A1** `as_known_at` before the chain's first interval answers `miss`, data and coverage null.
- **A2** Every row of the section 9 table, all three columns, and the three business-cut examples (including the
  `miss` for `as_of=2026-01-25T12:00:00-05:00` alone), as a parametrised test (fake repo and live).
- **A3** A correction changes cuts at or after its generation's first interval start and no earlier cut (FR-059).
- **A4** Cancelled then reinstated: excluded exactly between the two interval starts.
- **A5** `as_of` alone equals `as_known_at = as_of` plus `end_date = D(as_of)` in the caller's offset; two offsets
  of the same instant across midnight give different business dates and different scopes.
- **A6** Both parameters with K earlier than T and with K later than T.
- **A7** Erased pick answers `miss` + `generation_erased`; non-erased pick with `e(K) > 0` serves survivors with
  `erased_revisions_omitted` and never `verified-empty`.
- **A8** Shared activity with an erased middle revision: omitted at a cut where the erased interval starts at or
  before K (with `erased_revisions_omitted`), served at the earlier revision at a cut before the erased interval's
  start (`e(K) = 0`, no omission), present at the newer revision after the next survivor's start.
- **A9** Clock step back: publish with a stamp before the open interval's start; reads at `s2 <= K < s1` exclude it
  and answer `hit` (not `Unavailable`) although `newer_published` of the pick is 1; the snapshot pick and the
  activity known set agree.
- **A10** Same-microsecond intervals: `K = t` includes both generations' revisions; `K = t - 1µs` neither.
- **A11** Backfilled intervals answer like written ones; a backfill row inserted between two pages refuses the next
  page with `generation_changed`.
- **A12** Consistency: for a settled K after the newest interval start, the as-known-at set equals the current read
  (same ids, revision numbers and values).
- **A13** Pagination: walking a settled cut at limit 1..3 yields the full set with no gap or repeat while publishes of
  the same account commit between pages (including one that reuses an erased number); an erasure between pages
  refuses the next page.
- **A14** Cursor from a current read, or one with another `as_known_at` / `as_of` / date bound, is `InvalidCursor`.
- **A15** Future K (explicit, and via `as_of` alone) is `InvalidRequest`; K within `H` carries
  `as_known_at_unsettled`.
- **A16** `history_unavailable` is request-scoped (3.2) for each trigger: a picked revision without a recorded
  lifecycle, a chain with a surviving generation that has no interval (at a K after its first interval), and a
  returned row with an unexplained gap. In each case the response has no data and no partial page, and a following
  request whose page does not touch the cause (another business window, or a K before it) succeeds.
- **A17** Lifecycle backfill and gate: the pinned version tuple contains the current `PUBLISHER_VERSION`; the
  recomputed hash names exactly one lifecycle for every published revision in the fixtures (fixtures under every
  pinned version) **at the maximum stored precision**: every amount at the full DECIMAL scale of its column (and at
  zero scale, negative, and with trailing zeros), `valid_as_of` and `trade_at` with non-zero microseconds, `trade_at`
  NULL and non-NULL, values read back from MySQL rather than from the publisher's in-memory rows, so a
  normalisation mismatch fails this test instead of making every live revision unprovable; a tampered row stops with `lifecycle_unprovable` and stays unrecorded; while a migrator session
  of connection 1 is open, connection 2 (also as migrator, and as publisher) cannot write a backfill lifecycle
  (A: update; B: `backfill` row); after the closed flag, the backfill write is refused for every connection; any
  other update of `activity_revisions` is refused at every point of the apply order (A: the table is never
  unguarded during the trigger swap; B: the table's trigger is never changed).
- **A18** Live EXPLAIN of 5.2 uses `idx_activities_account_trade_date`, `uq_activity_revisions` and the intervals'
  `generation_id` index (no full scan of `activity_revisions` or the intervals); a synthetic account with 20k
  activities, 3 revisions each and 2k generations answers a 100-row page at a mid-history K with **p95 <= 300 ms**
  server side (repository + service, 50 warm runs) on the owner PC. No latency budget exists in
  `read_api/settings.py` today (only `READ_TIMEOUT_S = 15`); the test defines this one as a module constant.
- **A19** SQL-text test: every table in the new statements has the `owner_id = %s` predicate; another owner's account
  is `not found`.
- **A20** Envelope labelled `private_no_model`; `rolled_back` never appears on an activities read; no provider or
  network import (existing boundary tests extended to the new code path).
- **A21** `as_known_at` on positions and balances is `InvalidRequest`; snapshot `as_of` behaviour unchanged (existing
  #1643 tests pass untouched).
- **A22** Acceptance matrix: AT-33 and FR-054 rows move to `covered` for activities, citing these tests; the
  `activities_as_of_is_refused...` test is replaced.
- **A23** Number reuse after a head erasure (live, real publisher and eraser): erase the SnapTrade head, publish a
  CSV correction that takes the erased number (asserted), then a cut between the erasure and the new interval's
  start returns the previous revision and a cut after it returns the correction. Reverse-verified: the test fails if
  `KNOWN` is replaced by `generation_no <= MAX(generation_no at <= K)`.
- **A24** Erasure before #1643 (live): publish g1 (CSV) and g2 (SnapTrade, plus a SnapTrade-only middle revision of
  a shared activity), erase with the pre-#1643 eraser path (no interval writes), run the #1643 backfill. At K in
  `[t2, E)`: the answer carries `erased_revisions_omitted` and is never `verified-empty` (also on an otherwise empty
  first page with no business cut), and the shared activity with the gap is `history_unavailable`. Reverse-verified:
  the test fails if `p` is forced to 0 or the unexplained-gap check is removed.
- **A25** Backfill with two pre-#1643 generations of one chain at the same `published_at`: with the I1 `plan_chain`
  change both get an interval and K at that instant includes both; without it, `u > 0` and the read is
  `history_unavailable` (never a silently short set).
- **A26** Option B only: a `publisher` side row is refused when its revision is not the activity's effective
  revision, when its generation is not the chain head, and when `cancelled` / `active` contradicts `activities.status`.

## 11. Proposed implementation issues (not filed)

| # | Title | Size | Depends on | Scope |
|---|---|---|---|---|
| I1 | `feat(portfolio-db): record activity revision lifecycle (#1653)` | M | none | Option chosen in Q5. Migration `migrate_activity_lifecycle` (B: side table, its triggers, erasure delete and guard; A: column, INSERT trigger, `_v2` UPDATE trigger then drop of the old one), backfill session and closed-flag tables, apply order, grants and revokes text (incl. the reader's column SELECT on `erasure_tombstones`), publisher (and B: eraser) writes, B's publisher-row trigger checks, hash-verified backfill CLI over the pinned publisher versions (dry run default), `plan_chain` keeps zero-length intervals for `activities` chains, data-model 3.6 and privileges.md. Tests A16 (repository side), A17, A25, A26. |
| I2 | `feat(read-api): activity as-of and as-known-at reads over in-force intervals (#1653)` | M | I1 | Router param, service semantics (3.1-3.6), repository SQL 5.1/5.2 with the interval-based `KNOWN`, unplaced-generation check, pre-#1643 erasure flag `p`, gap rule with unexplained-gap refusal, `newer_published` ignored for activities, cursor scope and pin, new warnings and `history_unavailable`, settle horizon setting. Unit tests A1-A16, A19-A21. |
| I3 | `test(read-api): live MySQL acceptance for activity as-known-at (AT-33)` | S | I2 | Throwaway-schema tests A2, A8-A11, A13, A18 (with the p95 budget), A23, A24; acceptance matrix update A22. Could be batched into I2's PR if the PR stays reviewable. |
| I4 | `feat(snaptrade-cached): pass as_known_at through the DB-only provider and PM readers` | S | I2 | Only if the owner wants the parameter in OpenBB provider and PM/advisor callers now (Q2); otherwise deferred. |

Suggested batching (local CI is the gate): I1 alone (migration review), then I2 + I3 in one PR.

## 12. Open owner questions

- **Q1. Erased in-force period.** Default here: `miss` + `generation_erased` (same as snapshots). Alternative: serve
  the surviving revisions known at K (CSV activities really were known then) with `erased_revisions_omitted`. The
  default is more conservative; the alternative gives more data after an erasure.
- **Q2. Parameter name.** `as_known_at` (this design) or the PRD's `observed_before`? Note that `observed_at` on
  revisions is fetch time, not knowledge time (D1), so `observed_before` would read as a filter on that column.
  Also confirm `as_of` on activities means "occurred by `D(as_of)` and known at `as_of`" (3.1).
- **Q3. Snapshots.** Keep `as_known_at` refused on positions and balances, or accept it as a synonym of their
  knowledge-cut `as_of` for a uniform client contract?
- **Q4. Settle-date basis.** Is a `date_basis=settle` option needed (cash-ledger views), or is trade date enough for
  M6?
- **Q5. Lifecycle storage.** Option B, insert-only side table (recommended: no UPDATE on evidence, no trigger swap,
  one PK join, one more table in the erasure plan), or Option A, column with a narrowed immutability trigger
  (insert-time enforcement, UPDATE grant on an evidence table during the backfill)?
- **Q6. Live data.** (a) Has the activities publisher written to the live `openbb_portfolio` yet? If not, the I1
  backfill is a no-op and can ship as a guard that refuses to run on a non-empty set until reviewed. (b) Were any
  SnapTrade activities erased before #1643 was deployed (any `erasure_tombstones` row before the first written
  interval)? If so, the default (3.5) labels every as-known-at answer on those chains with `erased_revisions_omitted`
  and refuses unexplained revision gaps; the alternative is `history_unavailable` for every K on those chains until an
  owner-approved repair. (c) Has the #1643 backfill already been closed on the live database? If so, chains with two
  pre-#1643 generations at the same `published_at` stay `history_unavailable` unless the owner approves a one-off
  repair (3.5).
- **Q7. Settle horizon.** Is `H = 5 minutes` acceptable?
- **Q8. Business date zone and future instants.** (a) `D(T)` uses the caller's offset; should it instead use the
  account's or the exchange's zone (needs a stored zone per account or per instrument)? (b) With `as_of` alone,
  `K := T`, so a slightly-future `as_of` is refused for activities but accepted for snapshots. Keep the refusal
  (this design), or clamp `K` to the reader's clock with `as_known_at_unsettled` when only `as_of` is given? Should
  an explicit future `as_known_at` also be clamped rather than refused?

## 13. Out of scope and follow-up notes

**Generation numbering (follow-up note, not a #1653 decision).** This design makes knowledge time independent of
`generation_no`, so #1653 does not need numbers to be unique. A separate change could number new publishes from
`MAX(generation_no)` over the chain's intervals and generations (`+1`), so numbers are never reused after an erasure,
and add a uniqueness check on numbered intervals per chain. It changes the shared `SQL_LOCK_CHAIN` path, so every
snapshot publisher too; it would be its own issue if wanted.

**Erasure FK bug.** 
The latent erasure foreign-key bug (`activity_revisions.supersedes_revision_id` referencing a SnapTrade-only revision
that erasure deletes) is tracked as #1673 (erasure fails with 1451 when a kept activity revision supersedes an erased
SnapTrade-only revision). It is not part of #1653; the gap rule in 3.4 is written for the state after that fix.

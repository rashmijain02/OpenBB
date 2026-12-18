# Design: as-of and as-known-at reads for activities (#1653)

Status: **Draft for owner review.** Design only: no DDL, code or grant is changed by this document. Parent epic #1540;
gap from the acceptance matrix (#1586): AT-33 and FR-054 are `partial` because the canonical read API refuses
`as_of` on activities (`readapi::activities_as_of_is_refused_not_answered_with_todays_revisions`). Builds on #1643
(`canonical_generation_intervals`), which already answers snapshot as-of reads.

Companion documents: [data-model.md](../gh-1540-m1-offline-contract/data-model.md) sections 3.6 (events) and 3.11
(publication, "In-force history"), [privileges.md](../gh-1540-m1-offline-contract/privileges.md). PRD references
(FR-031, FR-054, FR-059, AT-33, the "common query semantics" of the canonical API) are to the owner's local PRD,
which is not copied here.

All examples are synthetic: placeholder ids, invented amounts and dates.

## 1. What exists today

| Piece | Behaviour relevant here |
|---|---|
| `publish/activities.py` (FS-029) | One InnoDB transaction per batch: receipt, one `canonical_generations` row for resource `activities` (a *publication checkpoint*, `snapshot_id` NULL), appended `activity_revisions` (each with `generation_id` = that checkpoint), compare-and-set of `activities.effective_revision_id`, and `intervals.move(..., 'publish')`. One source per batch; one revision per activity per batch (`duplicate_lineage_key`). Corrections append revision `n+1`; a cancellation is a correction with `lifecycle='cancelled'` and sets `activities.status='rejected'`; a later active correction reinstates. Header fields (class, dates, instrument) are immutable (`header_change_unsupported`). |
| `activity_revisions` | Immutable (`BEFORE UPDATE` trigger refuses every update). Holds values, `valid_as_of`, `observed_at`, `content_sha256`, `supersedes_revision_id`, `generation_id`. **Does not store `lifecycle`**: it is only inside `content_sha256`. |
| `intervals.py` / `migrate_generation_intervals` (#1643) | Half-open `[in_force_from, in_force_to)` per chain `(owner, account, resource)`, written in the same transaction as every pointer move. A writer's start is clamped to the open interval's start (clock step back). Erasure clears `generation_id` (bounds and `generation_no` kept) and opens an `erasure_restore` interval. Backfill rows (`opened_by='backfill'`) fill history before each chain's first interval; erased periods the backfill cannot number have `generation_no` NULL. Index `idx_..._from (owner_id, account_id, resource, in_force_from)`. |
| `publish/pointer_rollback.py` (#1640) | Refuses `activities` (`unsupported_resource`). The activities chain therefore only moves by publish and erasure restore, and **generation numbers of the activities chain are monotonic in in-force time** apart from restore intervals of an older number. |
| `erasure_mysql.py` (FS-039) | Deletes SnapTrade activity generations, the revisions only SnapTrade links carried and activities with no other source. Refuses when a shared activity's *effective* revision is SnapTrade (`shared_activity_effective`), so erasure never moves an effective pointer. |
| `read_api/service.py` + `repository.py` | Snapshot `as_of` = the generation in force at that instant (interval pick `ORDER BY in_force_from DESC, id DESC LIMIT 1` among `from <= T < to`); erased pick answers `miss` + `generation_erased`. Activities without `as_of`: effective revisions of `status='effective'` activities, keyset `(trade_date, id)`, page pin = generation id + a digest of the effective revision set. Activities with `as_of`: `InvalidRequest`. |
| Legacy import | Writes activities with `status='staged'`, revision 1 with `generation_id` NULL. Never served (not published). |

## 2. The two time axes

| Axis | Columns | Meaning | Query parameter |
|---|---|---|---|
| **Business (valid) time** | `activities.trade_date` (DATE, the axis); `settle_date`, `trade_at` (metadata) | When the economic event happened. Immutable per activity (header). | `as_of` (its calendar date, see 3.1), `start_date` / `end_date` (existing, inclusive) |
| **Knowledge (transaction) time** | `canonical_generation_intervals.in_force_from` of the activities chain, joined to `activity_revisions.generation_id` | When the canonical store *published* a revision, i.e. when readers could first see it. | `as_known_at` (new), and the knowledge part of `as_of` |

Decisions:

- **D1. Knowledge time is the interval timeline, never `published_at`, `observed_at` or `valid_as_of`.**
  `observed_at` is when the source was fetched (an approved row may publish hours later); `valid_as_of` is the
  source's as-of; `published_at` is the publisher's wall clock, which can be earlier than the interval start after a
  clock step back (the interval is clamped forward, `published_at` is not). Snapshot as-of reads already use the
  intervals; activities use the same source of truth so the two never disagree about "what was in force at K".
- **D2. Business time is day-granular on `trade_date`.** `trade_at` exists only for some rows and has mixed
  precision; using it would make "occurred by T" depend on `time_precision`. `settle_date` is not a filter axis in
  this design (owner question Q4).
- **D3. The knowledge horizon of the chain at K** is
  `N(K) = MAX(generation_no)` over the chain's intervals with `in_force_from <= K` (NULL numbers ignored).
  Because the activities chain has no rollback and a publish always takes `head + 1`, `N(K)` is the highest-numbered
  generation published by K, whether still present or erased since. A revision is **known at K** iff its generation
  belongs to the same chain and `generation_no <= N(K)`.
- **D4. The revision of an activity at K** is the known revision with the highest `revision_no` (equivalently the
  highest generation number: one revision per activity per batch). Its `lifecycle` decides inclusion: `cancelled`
  means the activity was rejected at K and is not returned.

## 3. Read semantics

### 3.1 Parameters

`GET /api/v1/portfolio/accounts/{account_id}/activities` gains `as_known_at` (timezone-qualified ISO 8601 instant,
same parsing and errors as `as_of`). Definitions, with `T = as_of`, `K = as_known_at`:

- `D(T)` = the calendar date of `T` **in the offset the caller supplied** (`2026-01-31T23:30:00-05:00` gives
  `2026-01-31`). No stored zone is needed and the caller's intent is preserved. The cursor scope records both the
  UTC instant and `D(T)`.
- Effective business bounds: `lo = start_date`, `hi = min(end_date, D(T))` (missing bounds open).

| Request | Knowledge cut | Business cut | Answer |
|---|---|---|---|
| neither | current (effective pointer) | `start_date..end_date` | Unchanged from today (effective revisions, `status='effective'`). |
| `as_of=T` | `K := T` | `trade_date <= D(T)` | "The account's activity history as it stood at T": events that occurred by T, at the revision known at T. |
| `as_known_at=K` | K | `start_date..end_date` only | Every activity known at K (any trade date, including future-dated ones), at the revision known at K. |
| both | K | `trade_date <= D(T)` | Events by `D(T)` as known at K. K may be earlier or later than T; no ordering constraint (K < T answers "what we knew at K about the period up to T"). |

Snapshot resources: `as_known_at` on positions or balances is refused (`InvalidRequest`) in this design; their
`as_of` keeps its #1643 meaning, which is already a knowledge cut (owner question Q3).

### 3.2 Resolution at K (steps, all in the request's consistent-snapshot transaction)

1. **Validate.** `K` timezone-qualified and representable. `K` later than the reader's clock is refused
   (`InvalidRequest`, "as_known_at is in the future"): a future cut is not reproducible.
2. **Pick** the interval in force at K with the existing `generation_as_of` query (resource `activities`).
   - No interval at or before K: `miss` (data and coverage null). Covers "before the chain's first interval",
     including chains whose history the backfill has not filled yet.
   - Pick erased (`generation_id` NULL): `miss` + warning `generation_erased`, data null (parity with snapshots;
     owner question Q1).
3. **Horizon**: `N(K)`, the interval count `c(K)` and erased count `e(K)` of the chain at `in_force_from <= K`
   (SQL 5.1). `N(K)` NULL with a non-erased pick cannot happen (integrity: `Unavailable`).
4. **Page** (SQL 5.2): activities of the account in the business bounds whose revision at K (D4) exists, is not
   cancelled, and is not ambiguous after an erasure (3.4), keyset `(trade_date, id)`.
5. **Envelope.** `meta.as_of` (UTC instant or null), `meta.as_known_at` (UTC instant), `meta.business_date`
   (`D(T)` or null), `meta.generation` = the picked generation (its `in_force_from` / `in_force_to`),
   `meta.coverage` null (activity checkpoints carry no completeness), `pagination.generation_id` = picked id.
   Each row carries the revision's `revision_no`, `valid_as_of`, `observed_at` as today.

`cache_state` of a resolved read: `hit`; `verified-empty` only when the page is the first, empty, has no business
cut at all (neither `as_of` nor dates) **and** `e(K) = 0`. Never `stale` (historical reads have no freshness
reference, as for snapshot `as_of`). Warnings: `erased_revisions_omitted` when `e(K) > 0` ("revisions published by
as_known_at were erased since; they are not served"); `as_known_at_unsettled` when `K` is within the settle horizon
`H` of the reader's clock (3.6). `rolled_back` never fires for activities (no rollback exists); a non-zero
`newer_published` on an activities pick is an integrity failure (`Unavailable`).

### 3.3 Corrections, cancellations, reversals

- A **correction** published in generation `g` changes the answer only for `K >= in_force_from(g)`. Earlier cuts keep
  the previous revision: no later correction changes a reproducible report (FR-059).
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
  `erased_revisions_omitted`. Erased activities simply do not appear. `N(K)` still counts the erased generation's
  number, which is harmless: its revisions no longer exist.
- **No stand-in revision.** A shared activity can lose a SnapTrade revision in the middle of its chain (the
  effective one is never erased). If the revision at K is `k` and revision `k+1` is missing while a later revision
  survives, then `k+1` may have been the one known at K; serving `k` would let an earlier revision stand in for
  erased data. Such an activity is **omitted** at that K (it is covered by the `erased_revisions_omitted` warning,
  since its erased revision's generation interval was cleared). Revision numbers are contiguous otherwise (the
  publisher appends `n+1`; legacy rows are revision 1), so a gap means erasure.
- **Erasure restore** interval (`opened_by='erasure_restore'`): an ordinary non-erased pick; `N(K)` keeps the
  higher erased number, the surviving set is the same.

### 3.5 Backfilled intervals

- Backfilled intervals are read exactly like written ones.
- Known backfill approximations (data-model 3.11) carry over: a restore followed by a later publish reads as erased up
  to that event (step 2 answers `miss` + `generation_erased` there); a restore dated at the owner's first tombstone may
  move the boundary of an erased period. For activities the surviving set is unaffected either way, only whether a
  period answers `miss`.
- Generations erased before #1643 whose bounds were deleted are attributed by the backfill to the previous generation;
  for activities that lowers `N(K)` in that period, which again changes nothing because those revisions are gone.
- Until the backfill runs, cuts before a chain's first interval are `miss`, never today's revisions.

### 3.6 Settled cuts and reproducibility

A publish stamps its interval start before it commits. A read at K close to "now" can run before a transaction that
will commit with `in_force_from <= K`; repeating the read after that commit returns more rows. Reads are therefore
reproducible only for **settled** cuts: `K <= reader_now - H`. Proposal: `H = 5 minutes` (far above the publisher's
transaction time and lock waits, configurable in `ReadApiSettings`). Unsettled cuts are answered with the warning
`as_known_at_unsettled`; they are still page-stable (section 6). The clamp in `intervals.move` only ever moves a start
*later*, so it cannot un-settle a settled cut.

## 4. Schema changes

### 4.1 `activity_revisions.lifecycle` (required)

The cancellation state of a non-effective revision is not stored anywhere readable: `activities.status` reflects only
the current effective revision, and FS-027 decisions identify cancellations only for source cancellations (an owner
approval of a cancelled revision is a plain `accepted`). Without it D4 cannot exclude an activity that was cancelled
at K and reinstated later.

Proposal (migration `migrate_activity_lifecycle`, dry run by default, same two-phase grant text pattern as #1643):

- `ALTER TABLE activity_revisions ADD COLUMN lifecycle ENUM('active','cancelled') NULL` (NULL = not yet recorded).
  `ALTER` is DDL; the immutability trigger does not fire.
- Publisher writes `lifecycle` on every new revision (part of `REVISION_COLUMNS`; content hash unchanged).
- `BEFORE INSERT` trigger: a revision with non-NULL `generation_id` must have non-NULL `lifecycle`; a `cancelled`
  revision must have `supersedes_revision_id` (mirrors the publisher rule that a cancellation is never revision 1).
- **Backfill of existing published revisions, hash-verified.** `content_sha256` covers publisher version, header,
  `valid_as_of`, type, amounts, currency, description and lifecycle, all stored. For each revision with
  `generation_id` NOT NULL and `lifecycle` NULL, recompute the hash with `active` and with `cancelled`; exactly one
  must match, else the backfill stops for that account with a code (`lifecycle_unprovable`) and the as-known-at read
  stays refused there (below). The `BEFORE UPDATE` trigger is replaced by one that still refuses every update except
  `lifecycle` from NULL to a value with every other column unchanged, and only while a migrator backfill session of
  the calling connection is open (the `CONNECTION_ID()` session pattern of #1643). A closed flag row then refuses it
  forever. Legacy revisions (`generation_id` NULL) stay NULL; they are never known (D3).
- Read rule: a picked revision with `lifecycle` NULL fails closed with a new error `history_unavailable` (HTTP 409,
  "as-known-at history is not complete for this account"), never a guess.

Alternative considered: an insert-only side table `activity_revision_lifecycles`. It avoids touching the revision
trigger but adds a join to every page and a second invariant to keep in step; rejected unless the owner prefers not
to amend the immutability trigger (Q5).

### 4.2 Nothing else

- No new column on intervals, generations or activities. `generation_no` on intervals and the existing
  `idx_canonical_generation_intervals_from` serve the horizon query.
- Indexes used by the page query: `idx_activities_account_trade_date (account_id, trade_date)` (InnoDB appends the PK
  `id`, so it orders `(trade_date, id)`), `uq_activity_revisions (activity_id, revision_no)` for the per-activity
  probes, `canonical_generations` PK for `generation_id`. No new index is required at personal scale. If EXPLAIN on
  the live schema (A18) shows a revision scan per probe, add `INDEX (activity_id, generation_id)` on
  `activity_revisions` in the same migration.

## 5. SQL shape

Every statement is parameterised and filters every table on `owner_id = %s`, like the existing `QUERIES`. Resource is a
parameter (`'activities'`).

### 5.1 Horizon at K

```sql
SELECT MAX(i.generation_no)                       AS known_no,
       COUNT(*)                                   AS intervals,
       COALESCE(SUM(i.generation_id IS NULL), 0)  AS erased
FROM canonical_generation_intervals i
WHERE i.owner_id = %s AND i.account_id = %s AND i.resource = %s
  AND i.in_force_from <= %s;                       -- K
```

The pick uses the existing `generation_as_of` statement unchanged.

### 5.2 One page at K

```sql
SELECT a.id, a.activity_class, a.trade_date, a.trade_at, a.time_precision, a.settle_date,
       a.instrument_id, r.revision_no, r.valid_as_of, r.observed_at, r.original_type,
       <vstate columns of r>, r.currency, r.description, r.lifecycle
FROM activities a
JOIN activity_revisions r
  ON r.owner_id = %s AND r.owner_id = a.owner_id AND r.activity_id = a.id
JOIN canonical_generations g
  ON g.owner_id = %s AND g.owner_id = r.owner_id AND g.id = r.generation_id
 AND g.account_id = a.account_id AND g.resource = %s
WHERE a.owner_id = %s AND a.account_id = %s
  AND a.trade_date >= %s AND a.trade_date <= %s              -- lo, hi (3.1)
  AND (a.trade_date, a.id) > (%s, %s)                        -- keyset
  AND g.generation_no <= %s                                  -- N(K)
  -- D4: r is the newest revision known at K
  AND NOT EXISTS (
        SELECT 1 FROM activity_revisions r2
        JOIN canonical_generations g2
          ON g2.owner_id = %s AND g2.owner_id = r2.owner_id AND g2.id = r2.generation_id
        WHERE r2.owner_id = %s AND r2.activity_id = a.id
          AND r2.revision_no > r.revision_no AND g2.generation_no <= %s)
  -- 3.4: no erased revision right after r while a later one survives
  AND NOT (
        NOT EXISTS (SELECT 1 FROM activity_revisions r3
                    WHERE r3.owner_id = %s AND r3.activity_id = a.id
                      AND r3.revision_no = r.revision_no + 1)
        AND EXISTS (SELECT 1 FROM activity_revisions r4
                    WHERE r4.owner_id = %s AND r4.activity_id = a.id
                      AND r4.revision_no > r.revision_no + 1))
  -- D4: cancelled at K is not returned; NULL is returned and fails closed in the service
  AND (r.lifecycle IS NULL OR r.lifecycle = 'active')
ORDER BY a.trade_date, a.id
LIMIT %s;                                                    -- limit + 1
```

Notes:

- `a.status` is deliberately absent (3.3). Legacy staged activities never match (their revision has no generation).
- Activities created after K are scanned and rejected by `g.generation_no <= N(K)`; the cost is bounded by the
  business window. Acceptance A18 sets a budget.
- The current (no-cut) query is unchanged.

## 6. Pagination stability

- Cursor scope (the string `codec.encode_cursor` binds) becomes
  `resource|account|as_of_utc|business_date|as_known_at_utc|start|end`. Cursors issued before the change have a
  different scope and are refused as `InvalidCursor` (they live for one paging session; acceptable).
- Pin of an as-known-at page: `k:{picked_generation_id}:{N(K)}:{c(K)}:{e(K)}`. For a settled K the page set can only
  change by
  - an erasure (clears `generation_id`: `e(K)` changes; or deletes the picked generation: the pick changes),
  - a backfill row before the chain's first interval (`c(K)` changes),
  - an unsettled publish committing at `<= K` (`N(K)` and `c(K)` change).
  Each changes the pin, and the next page is refused with `generation_changed`, never mixed. A new publish after K
  never changes the pin, so paging a historical cut is not disturbed by ongoing syncs (unlike the current read,
  whose pin includes the live watermark).
- The keyset `(trade_date, id)` is unique and immutable (header fields never change), so no row is repeated or skipped
  inside one pin.
- The current-read pin (generation id + effective-revision watermark) is unchanged.

## 7. Privileges

- `pdp_reader` already has table-level SELECT on `activities`, `activity_revisions`, `canonical_generations` and
  `canonical_generation_intervals`; the new `lifecycle` column is covered. **No new reader grant.**
- `pdp_publisher`: INSERT on `activity_revisions` already; the new column needs nothing more.
- `pdp_migrator`: ALTER and TRIGGER (existing); for the backfill only, column UPDATE `(lifecycle)` on
  `activity_revisions`, column SELECT on the hashed columns of `activity_revisions` and `activities` (header), INSERT
  and column UPDATE `(closed_at)` on the new backfill session table, all revoked by the required `--emit-revokes`
  step that also sets the closed flag. No DELETE, no table UPDATE, no `*.*`.
- `pdp_eraser`: unchanged (it deletes revisions, never updates them).
- privileges.md gets a "Activity revision lifecycle (#1653)" section in the same style as "Generation in-force
  intervals".

## 8. Edge cases

| Case | Behaviour |
|---|---|
| **Clock step back at publish** (stamp `s2` earlier than the open interval's start `s1`) | Interval of the new generation starts at `s1` (clamped), `published_at = s2`. For `s2 <= K < s1` the new revisions are *not* known (D1): the same answer as the snapshot pick. |
| **Same-microsecond close/open** (two publishes stamped `t`, or a clamp to the same start) | Intervals `g2 [t, t)` and `g3 [t, ...)`. At `K = t`, `N = 3` (both start at `t`) and the pick is `g3`; `g2`'s revisions are included, which is correct because `g2` committed before `g3`. For `K < t` neither. `g2` alone is never observable, as for snapshots. |
| **K inside an erased period** | `miss` + `generation_erased`, data null (Q1). |
| **K after an erasure, outside erased periods** | Surviving revisions known at K + `erased_revisions_omitted`. |
| **Shared activity lost a middle revision** | Omitted at cuts whose revision at K precedes the gap (3.4). |
| **K before the chain's first interval** (new account, or history not yet backfilled) | `miss`. |
| **Future K** | `InvalidRequest`. |
| **K within `H` of now** | Answered, warning `as_known_at_unsettled`, page-stable via the pin. |
| **Reader clock behind the DB stamps** | A K accepted as "not future" may lie after the newest interval start; the answer equals the current set at that moment and is flagged unsettled. No wrong data, only the warning. |
| **Cancelled then reinstated** | Excluded between the cancellation's start and the reinstatement's start; included before and after. |
| **Revision with `lifecycle` NULL picked** | `history_unavailable` (409), whole request; no partial page. |
| **Business cut excludes every row** | `hit` with `[]` (a date cut never proves completeness), never `verified-empty`. |
| **`as_known_at` on positions/balances** | `InvalidRequest` (Q3). |
| **Account kind without activities** | Every kind supports activities (`SUPPORTED_KINDS`); `unsupported` is unchanged for other resources. |
| **Owner predicate** | Every table in 5.1/5.2 filtered on `owner_id`; foreign or unknown account is `not found` as today. |

## 9. Worked example (synthetic)

Account `A` (placeholder id), source `csv_import` (C) and `snaptrade` (S). Instants are UTC.

| Step | Instant | Generation | Content |
|---|---|---|---|
| 1 | `t1` 2026-02-01T10:00Z | g1 (C) | X r1: BUY 10 @ 100.00, trade 2026-01-05; Y r1: DIV 5.00, trade 2026-01-20 |
| 2 | `t2` 2026-02-02T10:00Z | g2 (C) | X r2: units corrected to 12 |
| 3 | `t3` 2026-02-03T10:00Z | g3 (S) | Z r1: SELL 3, trade 2026-01-28 |
| 4 | `t4` 2026-02-04T10:00Z | g4 (C) | Y r2: cancelled |
| 5 | `t5` 2026-02-05T10:00Z | g5 (S) | Z r2: units corrected to 4 |
| 6 | `E` 2026-02-06T10:00Z | erasure of S | g3, g5, Z deleted; g4 restored |

Intervals after step 6: g1 `[t1,t2)`, g2 `[t2,t3)`, erased(3) `[t3,t4)`, g4 `[t4,t5)`, erased(5) `[t5,E)`,
g4 `[E, -)` (`erasure_restore`).

| `as_known_at` | Answer after step 6 | Answer before step 6 |
|---|---|---|
| `< t1` | `miss` | `miss` |
| `[t1, t2)` | X r1, Y r1 | same |
| `[t2, t3)` | X r2, Y r1 | same |
| `[t3, t4)` | `miss` + `generation_erased` | X r2, Y r1, Z r1 |
| `[t4, t5)` | X r2 + `erased_revisions_omitted` | X r2, Z r1 |
| `[t5, E)` | `miss` + `generation_erased` | X r2, Z r2 |
| `>= E` | X r2 + `erased_revisions_omitted` | n/a |

Business cut: `as_of=2026-01-25T12:00:00-05:00, as_known_at=t2+1s` returns X r2 and Y r1 (`D(T)` 2026-01-25);
`as_of=2026-01-25T12:00:00-05:00` alone (K is after step 5, before step 6) returns X r2 only (Y is cancelled at that
K, Z trades after `D(T)`).

## 10. Acceptance (testable)

Unit tests use the fake repository and SQL-text assertions; live tests use a throwaway schema with temp HOME and dead
`DB_*` / `MYSQL_*` (repo rule), synthetic rows only.

- **A1** `as_known_at` before the chain's first interval answers `miss`, data and coverage null.
- **A2** Every row of the section 9 table, both columns, as a parametrised test (fake repo and live).
- **A3** A correction changes cuts at or after its generation's interval start and no earlier cut (FR-059).
- **A4** Cancelled then reinstated: excluded exactly between the two interval starts.
- **A5** `as_of` alone equals `as_known_at = as_of` plus `end_date = D(as_of)` in the caller's offset; two offsets
  of the same instant across midnight give different business dates and different scopes.
- **A6** Both parameters with K earlier than T and with K later than T.
- **A7** Erased pick answers `miss` + `generation_erased`; non-erased pick with `e(K) > 0` serves survivors with
  `erased_revisions_omitted` and never `verified-empty`.
- **A8** Shared activity with an erased middle revision is omitted at the earlier cut, present at later cuts.
- **A9** Clock step back: publish with a stamp before the open interval's start; reads at `s2 <= K < s1` exclude it;
  the snapshot pick and the activity horizon agree.
- **A10** Same-microsecond intervals: `K = t` includes both generations' revisions; `K = t - 1µs` neither.
- **A11** Backfilled intervals answer like written ones; a backfill row inserted between two pages refuses the next
  page with `generation_changed`.
- **A12** Consistency: for a settled K after the newest interval start, the as-known-at set equals the current read
  (same ids, revision numbers and values).
- **A13** Pagination: walking a settled cut at limit 1..3 yields the full set with no gap or repeat while publishes of
  the same account commit between pages; an erasure between pages refuses the next page.
- **A14** Cursor from a current read, or one with another `as_known_at` / `as_of` / date bound, is `InvalidCursor`.
- **A15** Future K is `InvalidRequest`; K within `H` carries `as_known_at_unsettled`.
- **A16** A picked revision with `lifecycle` NULL gives `history_unavailable` for the whole request.
- **A17** Lifecycle backfill: recomputed hash matches exactly one lifecycle for every published revision in the
  fixtures; a tampered row stops with `lifecycle_unprovable`; after the closed flag, an UPDATE of `lifecycle` is
  refused by the trigger; any other column update is still refused.
- **A18** Live EXPLAIN of 5.2 uses `idx_activities_account_trade_date` and `uq_activity_revisions` (no full scan of
  `activity_revisions`); a synthetic account with 20k activities and 3 revisions each answers a 100-row page within
  the read API's existing latency budget on the owner PC.
- **A19** SQL-text test: every table in the new statements has the `owner_id = %s` predicate; another owner's account
  is `not found`.
- **A20** Envelope labelled `private_no_model`; `rolled_back` never appears on an activities read; no provider or
  network import (existing boundary tests extended to the new code path).
- **A21** `as_known_at` on positions and balances is `InvalidRequest`; snapshot `as_of` behaviour unchanged (existing
  #1643 tests pass untouched).
- **A22** Acceptance matrix: AT-33 and FR-054 rows move to `covered` for activities, citing these tests; the
  `activities_as_of_is_refused...` test is replaced.

## 11. Proposed implementation issues (not filed)

| # | Title | Size | Depends on | Scope |
|---|---|---|---|---|
| I1 | `feat(portfolio-db): record activity revision lifecycle (#1653)` | M | none | Migration `migrate_activity_lifecycle` (column, INSERT trigger, narrowed UPDATE trigger, backfill session and closed flag, grants and revokes text), publisher writes `lifecycle`, hash-verified backfill CLI (dry run default), data-model 3.6 and privileges.md. Tests A16 (repository side), A17. |
| I2 | `feat(read-api): activity as-of and as-known-at reads over in-force intervals (#1653)` | M | I1 | Router param, service semantics (3.1-3.6), repository SQL 5.1/5.2, cursor scope and pin, new warnings and `history_unavailable`, settle horizon setting. Unit tests A1-A16, A19-A21 on the fake repo and SQL text. |
| I3 | `test(read-api): live MySQL acceptance for activity as-known-at (AT-33)` | S | I2 | Throwaway-schema tests A2, A8-A11, A13, A18; acceptance matrix update A22. Could be batched into I2's PR if the PR stays reviewable. |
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
- **Q5. Lifecycle storage.** Column on `activity_revisions` with a narrowed immutability trigger (recommended) or an
  insert-only side table?
- **Q6. Live data.** Has the activities publisher written to the live `openbb_portfolio` yet? If not, the I1 backfill
  is a no-op and can ship as a guard that refuses to run on a non-empty set until reviewed.
- **Q7. Settle horizon.** Is `H = 5 minutes` acceptable, and should future cuts be refused (this design) or clamped to
  now with the unsettled warning?

## 13. Observation outside scope (to verify, not changed here)

`activity_revisions.supersedes_revision_id` is a foreign key to `activity_revisions`. Erasure deletes SnapTrade
revisions of shared activities that no other source link keeps (3.4). If a kept revision supersedes a deleted one, the
delete would hit that key. Worth a targeted erasure test with a shared activity whose middle revision is SnapTrade-only;
if it fails, that is an erasure issue, not part of #1653.

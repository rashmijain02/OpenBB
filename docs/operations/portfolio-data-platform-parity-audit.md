# Portfolio data platform: UX / API / MCP parity audit

Issue #1687 (program `portfolio-data-platform`, epic #1540). The owner's definition of
done is "a consistent UX, API and MCP". This audit lists what each surface exposes for
the portfolio data platform (PDP) and where the surfaces disagree.

It is a read-only code audit of `origin/portfolio` at `a0e8f2ab4` (2026-12-17). No live
DB, no SnapTrade call and nothing was run. Companion docs:
[acceptance matrix](portfolio-data-platform-acceptance-matrix.md) and
[runbook](portfolio-data-platform-runbook.md).

**Owner decision (2026-12-17):** MCP exposes status, coverage and freshness only.
Fidelity facts stay private. Any MCP tool that exposes facts is a defect. Any status
that the API has and MCP lacks is a gap.

## 1. Surfaces and path abbreviations

| Abbrev | Surface | Entry point |
|---|---|---|
| **UX** | Workspace advisor app: widgets and apps | `deploy/docker/advisor-demo/advisor_demo/apps.py:455-575`; widgets in `IW/widgets.py`, `IW/connector_panel.py`, `IW/sync_batches.py` |
| **OWN** | Import-wizard owner and token routes (FastAPI) | `IW/app.py`, `IW/connector_routes.py`, `IW/connector_panel.py`, `IW/sync_batches.py`, `IW/auto_publish_routes.py`, `IW/pointer_rollback_routes.py` |
| **API** | Canonical read API `/api/v1/portfolio` | `PDB/read_api/router.py`, `PDB/read_api/service.py` |
| **MAPI** | Mirror read API `/api/v1/broker-cache` | `SC/read_api/router.py`, `SC/read_api/service.py` |
| **CLI** | Operator CLIs | `PDB/connector_cli.py`, `PDB/publish/pointer_rollback.py`, `PDB/erasure_ledger.py`, `PDB/rebuild_verifier.py`, `PDB/metrics_exporter.py` |
| **MCP** | MCP tools | `openbb_platform/extensions/mcp_server/openbb_mcp_server/` (`MCP/`); policy in `MCP/assets/capability_policy.json` (`POL`) |

Path prefixes:
- `IW` = `openbb_platform/tools/portfolio_utils/portfolio_utils/import_wizard`
- `PDB` = `openbb_platform/tools/portfolio_utils/portfolio_utils/portfolio_db`
- `SC` = `openbb_platform/tools/portfolio_utils/portfolio_utils/snaptrade_cache`
- `PR` = `openbb_platform/extensions/portfolio/openbb_portfolio`
- `PI` = `openbb_platform/extensions/portfolio_intel/openbb_portfolio_intel/widget_backend`

## 2. Capability × surface matrix

Legend:
- **P** = present.
- **M** = missing.
- **I** = present but inconsistent with another surface (see section 3).
- **D** = deliberately absent (privacy design).
- **X** = defect against the owner rule.

| Capability | UX (widgets) | OWN routes | API `/api/v1/portfolio` | MAPI `/broker-cache` | CLI | MCP |
|---|---|---|---|---|---|---|
| Accounts list | I: legacy register. Canonical only when `IMPORT_WIZARD_ADVISOR_CANONICAL` is on, through its own SQL (`IW/advisor_canonical.py:84-105`) | P: panel accounts (`IW/connector_panel.py:395-456`) | P (`router.py:152-166`) | D: refs only | M | D |
| Positions | I: `portfolio_summary` reads the legacy basket unless `PORTFOLIO_WIDGETS_CANONICAL` is on (`PR/portfolio_router.py:403-423`) | M | P (`service.py:118-134`) | D | M (verifier only) | **X**: basket values (4.1) |
| Balances | I: KPIs as floats (`IW/networth.py:265-266`) | M | P (`service.py:137-145`) | D | M | D |
| Activities | M: no activity widget | M | P (`service.py:148-164`) | D | M | D |
| As-of reads (positions, balances) | M: no as-of picker | M | P: `as_of` with in-force intervals (`service.py:20-27`, `:379-387`) | M | P: `pointer_rollback list` | M |
| As-known-at activities | M | M | **M**: 400 `invalid_request` (`service.py:317-321`; #1653) | M | M | M |
| History series | I: `portfolio_snapshots` (basket sums) and `advisor/networth/history` | P | P: `GET /portfolio/positions/history`, the widget reader's canonical series without rolled-away or erased generations; owner-wide, not paged (`read_api/history.py`; #1770) | M | M | **X**: `portfolio_portfolio_snapshots` totals (4.1) |
| Coverage | I: markdown string (`IW/app.py:454-484`); panel `coverage_complete/incomplete` | P | I: `meta.coverage{completeness,row_count}` (`service.py:416-420`) | P: `/coverage` (`SC/read_api/service.py:148-164`) | M | **M** (gap) |
| Freshness | I: panel `never/fresh/warn/escalate` (`IW/connector_panel.py:190-204`); advisor accounts `fresh/stale/unknown/unavailable` in days | P | I: `cache_state=stale` only, `>` 36 h, no escalate (`service.py:448-457`) | I: `last_success_at` only, no class (`SC/read_api/service.py:371-377`) | P: metrics `snaptrade_worker_freshness` (`PDB/metrics_exporter.py:320`) | **M** for PDP. The FMP-cache `intelligence_pi_ops_freshness` exists (`PI/ops_health.py:275-306`) |
| Connector status | P: `snaptrade_status` widget (`IW/connector_panel.py:529`) | P: `/connectors/{p}/status` and `/advisor/connectors/{p}/status` | M | P: `/sync-status` | P: `connector_cli status` | **M** (gap). Denied by `deny-snaptrade-connector-panel` (`POL:467`) |
| Sync jobs and runs | M | P: `POST sync-jobs`, `GET sync-jobs/{id}` | M | P: `/sync-status` runs | P: worker CLI | M |
| Consent grant / revoke | **M**: no UI path; owner console is mapping-only (`IW/owner_console.py:7-15`) | P (`IW/connector_routes.py:219,238`) | M | M | M: no consent status in `connector_cli` | M: consent *state* (status only) is a gap |
| Pause / resume / disconnect | M | P | M | M | P (`PDB/connector_cli.py`) | M (status only; actions D) |
| Approvals: sync batches | I: widget exists but **always 503**, because there is no production stager (`IW/sync_batches.py:160-165`, `:375-376`) | P (`IW/sync_batches.py:560-623`) | M | M | M | M (pending-count gap) |
| Approvals: account mapping decisions | P: owner console | P (`IW/connector_panel.py:635-702`) | M | M | M | M |
| Auto-publish policy | M | P (`IW/auto_publish_routes.py:137-203`) | M | M | M | M |
| Erasure preview / confirm | M | P (`IW/connector_routes.py:295-319`) | P: `generation_erased` warning | M | P: `erasure_ledger` status, reapply, anchor | M: fence *state* is a gap |
| Pointer rollback | M | P: GET and POST `/owner/pointer-rollback` (`IW/pointer_rollback_routes.py:119-161`) | P: `rolled_back` warning and `generation.rolled_back` (`service.py:187`, `:432-439`) | M | P | M: "rolled back" state is a gap |
| Rebuild verification | M | M | M | P: `/receipts/{id}` | P: `rebuild_verifier` | M |
| Metrics | M | M | M | M | P: loopback `/metrics` exporter | M for PDP. FMP ops views only (`PI/ops_health.py:154-436`) |
| Capabilities (per account/resource) | I: panel only | P | I: `unsupported` cache_state | P: `/capabilities` | M | M |

**Summary:**
- The canonical read API is the only surface with an envelope that is complete and consistent. No Workspace widget reads it.
- The advisor UI still runs mostly on the legacy store, behind two separate opt-in flags.
- The owner write actions (consent, pause/resume/disconnect, erasure, rollback, auto-publish, batch approvals) have routes but no UI.
- MCP has no PDP status tool at all, but still exposes legacy Fidelity-derived facts.

## 3. Concrete inconsistencies

**Update (#1695):** E1, E2, N2, N4 (panel text), U2 and the `erasure_ledger` part of
U5 are resolved. One contract now lives in
`PDB/wire_contract.py`: the `{code, message, retryable}` error object (wizard bodies
keep `detail` for one release), 401 `unauthorized` for a bad token, `Retry-After` on
every 503, RFC 3339 UTC instants with `Z`, and the names `last_successful_retrieval_at`
and `last_publication_at`. `last_successful_publication_at` (panel) and
`last_success_at` (MAPI summary) are still emitted as deprecated aliases. The API
`meta.retrieved_at` / `published_at` stay: they describe the generation served, not the
connector's last run.

### 3.1 Names

| # | Concept | Spellings | Evidence |
|---|---|---|---|
| N1 | Last good retrieval | `last_successful_retrieval_at` (control, panel); `last_success_at` (MAPI summary, worker health); `retrieved_at` (API meta, batch rows) | `PDB/connector_control.py:741`; `SC/read_api/service.py:375`; `service.py:414`; `IW/sync_batches.py:335-356` |
| N2 | Last publication | `last_publication_at` (control, CLI); `last_successful_publication_at` (panel); `published_at` (API) | `PDB/connector_control.py:742`; `IW/connector_panel.py:336`; `service.py:415` |
| N3 | "As of" | panel `data_as_of` = newest `complete_through` date; batch `data_as_of` = `valid_as_of` date; API `as_of` (request instant) plus `source_as_of` (instant) | `IW/connector_panel.py:337`; `IW/sync_batches.py`; `service.py:338-341`, `:413` |
| N4 | Verified empty | `verified-empty` (API `cache_state`) vs `verified_empty` (panel coverage) | `service.py:429`; `IW/connector_panel.py:101` |
| N5 | Error code key | `errors[].code` (API, MAPI); `reason` (batches, rollback, auto-publish, erasure); `blocked_reason` (sync job); no code at all (consent, pause, resume: `message` only); `refused` (CLIs) | `errors.py:237-239`; `IW/connector_routes.py:144-149`; `PDB/connector_cli.py:294` |
| N6 | Policy version | auto-publish returns the same value as both `version` and `policy_epoch` | `IW/auto_publish_routes.py:170-174` |
| N7 | Freshness `fresh_pct` (MCP ops) | a fraction in `pi_ops_coverage`, a percent in `pi_ops_freshness` | `PI/ops_health.py:250`, `:291` |

### 3.2 Units and formats

| # | Item | Detail | Evidence |
|---|---|---|---|
| U1 | Money | API: exact decimal string plus `<col>_state`. Advisor KPIs: `float` rounded to cents, or a status word in `value`. MCP basket tools: raw DataFrame floats. | `PDB/read_api/codec.py:40-48`; `IW/networth.py:265-266`, `:787-792`; `PR/portfolio_router.py:190-198` |
| U2 | Instants | API and MAPI: `...Z` (`codec.instant`). Control plane and `connector_cli`: `+00:00` (`_iso`). Panel publication: passed through raw. | `PDB/read_api/codec.py:57-63`; `PDB/connector_control.py:389-390`; `IW/connector_panel.py:336` |
| U3 | Freshness thresholds | Shared module: warn `>=` 36 h, escalate `>=` 72 h. API: stale only, strict `>`, no escalate. `pm/canonical.py` keeps its own 36 h copy (`>`). Advisor accounts: `cadence_days` in days. So the same data at exactly 36 h reads "warn" on the panel and "hit" on the API. | `PDB/freshness.py:18-41`; `service.py:450`; `portfolio_utils/pm/canonical.py:72`, `:357-358`; `IW/advisor_accounts.py:38`, `:197-198` |
| U4 | Freshness vocabulary | `fresh/warn/escalate/unknown` (worker, metrics); `never/fresh/warn/escalate/null` (panel); `hit/stale` (API); `fresh/stale/unknown/unavailable` (advisor accounts) | as U3; `PDB/metrics_exporter.py:108` |
| U5 | CLI output | `connector_cli`, `pointer_rollback`, `rebuild_verifier`: JSON. `erasure_ledger`: plain text (`refused: <code>`). Exit codes: 0/1/2 everywhere, except `rebuild_verifier` uses 0-7. | `PDB/erasure_ledger.py:530-560`; `PDB/rebuild_verifier.py:1021-1030` |
| U6 | Reason capture | `connector_cli --reason-file` keeps a SHA-256 only. `pointer_rollback --reason` takes the reason inline (shell history) and stores the text in the decision row. | `PDB/connector_cli.py:155-160`; `PDB/publish/pointer_rollback.py:665`, `:438-447` |
| U7 | CLI owner binding | `connector_cli` refuses unless `--owner` equals `IMPORT_WIZARD_OWNER_ID`. `pointer_rollback`, `erasure_ledger` and `rebuild_verifier` only check the format (or nothing). | `PDB/connector_cli.py:27-30`, `:283`; `PDB/erasure_ledger.py:546-548` |

### 3.3 Warnings

- **API** returns a `warnings[]` list of `{code, message}`. Codes: `stale`, `rolled_back`, `incomplete_generation`, `legacy_unverified`, `generation_erased` (`service.py:77-80`, `:432-458`).
- **MAPI** always returns `warnings: []` (`SC/read_api/service.py:219`). Staleness is not signalled.
- **The advisor canonical path** puts `cache_state` and `provenance` on rows (`IW/advisor_canonical.py:390-409`) but has no `warnings` list. Rollback, erased and partial warnings never reach the UI.
- **MCP basket tools** return no warnings, no `as_of` and no freshness (`PR/portfolio_router.py:190-198`).

### 3.4 Error codes and auth

| # | Item | Detail | Evidence |
|---|---|---|---|
| E1 | Bad token | API and MAPI: **401** `unauthorized` in the envelope. Wizard: **403** `{"detail": ...}`, without the `{message, detail}` shape its own handler uses. | `errors.py:278-283`; `IW/app.py:335-341`, `:279-284` |
| E2 | Not configured | API: 503 `not_configured` with `Retry-After`. Wizard: 503 `{"detail"}` or `{"message"}`, without `Retry-After`. | `router.py:94-96`; `IW/app.py:336`; `IW/sync_batches.py:375-376` |
| E3 | Owner gating on GET | Only `GET /owner/pointer-rollback` needs the owner session. Sync-batch, auto-publish and status GETs need the widget token only. | `IW/pointer_rollback_routes.py:119-133` |
| E4 | Provider validation | `connector_routes` accepts any `PROVIDERS` value. Panel and batches accept `snaptrade` only. `erasure_ledger --provider` has no choices. | `IW/connector_routes.py:132-135`; `PDB/erasure_ledger.py:499` |

### 3.5 Empty-state behaviour

| Surface | No data yet | Verified empty | Not configured |
|---|---|---|---|
| API resource | 200, `data: null`, `cache_state: miss`, coverage null | 200, `[]`, `verified-empty` | 503 `not_configured` |
| API accounts list | 200, `[]`, `cache_state: hit` (should be `miss` or `verified-empty`; `service.py:290`) | same | 503 |
| MAPI lists | 200, `[]`, `cache_state: miss` (`SC/read_api/service.py:270-271`) | n/a | 503 |
| Panel accounts | `[]` | `[]` | 503 |
| Sync batches widget | **503 always** (no stager) | n/a | 503 |
| Advisor coverage | a markdown string | markdown | 503 (canonical misconfigured) |
| MCP basket tools | bare `[]` (`PR/portfolio_router.py:524-525`) | `[]` | n/a |

The same "nothing yet" state reads as `miss`, `hit`, `[]`, a markdown sentence, or a 503, depending on the surface.

## 4. MCP: fact exposure and status gaps

### 4.1 Defects: MCP tools that expose facts (owner rule violated)

The `portfolio-custom-private` rule (`POL:538-548`) admits every `/portfolio/` and
`/espp/` path to the `portfolio-read` and `portfolio-ops` profiles. Only the five
paths in `deny-raw-portfolio-private` (`POL:450-465`) are denied.

`MCP/adapters/portfolio.py:13-35` approves these tools, and they return Fidelity-derived
facts while `PORTFOLIO_WIDGETS_CANONICAL` is off (it was the default before #1729; unset now means `auto`):

| Tool | What it returns | Evidence |
|---|---|---|
| `portfolio_portfolio_summary` | per-symbol basket rows: weights and values from the Fidelity positions import | `PR/portfolio_router.py:403-423`; basket source `IW/publish.py:12-31` |
| `portfolio_portfolio_performance` | per-symbol returns | `PR/portfolio_router.py:483-499` |
| `portfolio_portfolio_snapshots` | `total_cost_basis`, `total_current_value`, `total_gain_loss` per date | `PR/portfolio_router.py:502-533` |
| `portfolio_espp_purchases` | ESPP quantities, prices, values | `PR/portfolio_router.py:541-544` |

`_private_records` only drops the account and owner columns (`PR/portfolio_router.py:190-198`).

With the flag on, `MCP/adapters/portfolio.py:80-90` withholds `canonical.WIDGET_IDS`
(`PR/canonical.py:66-74`). That list does **not** include `/espp/purchases`, so ESPP
stays exposed either way.

The `private-intelligence-reads` rule (`POL:410-438`) admits `/pi/xray`, `/pi/lookthrough`,
`/pi/concentration`, `/pi/whatif`, `/pi/attribution`, `/pi/risk`, `/pi/paper`,
`/tt/position` and others. These compute from `Portfolio_Positions` (Fidelity) through
`resolve_scope` (`PI/account_scope.py:122-151`, `:300-341`). Their outputs are derived
facts: weights, HHI, exposures, a held flag. Strictly under the owner rule these are
facts too. **Owner call needed** on whether derived analytics count as "facts".

What is correctly blocked:
- `snaptrade_cached` (provider-only, `POL:440-448`)
- `/portfolio/positions`, `allocation`, `cost_basis`, `tax_summary`
- the panel status route (`POL:467`)
- the canonical read API and MAPI, which are not mounted in the platform app (`router.py:3-6`; `SC/read_api/router.py:3-5`)

### 4.2 Gaps: status that other surfaces have and MCP lacks

MCP has no tool for any of these:
- PDP connector status (state, blocked reason, policy epoch)
- freshness class
- coverage completeness per account and resource
- consent state (active, expired, revoked; no dates or ids)
- pending approvals count
- erasure fence open or closed
- "rolled back" flag

The only freshness and coverage tools, `intelligence_pi_ops_coverage` and
`intelligence_pi_ops_freshness`, describe the FMP cache (`PI/ops_health.py:237-306`).
The traceability note "D5 status allowlist" (`POL:800`) has no MCP-side implementation.
`docs/operations/portfolio-mcp.md` calls `portfolio-read` "sanitized" without mentioning
the basket values.

## 5. Prioritised gap list (demo blockers first)

1. **MCP exposes Fidelity facts** (4.1). It violates the owner rule. A demo of the AI
   sidebar or MCP would show private values.
2. **No PDP status/coverage/freshness MCP tool** (4.2). This is the only thing MCP is
   meant to show, and nothing exists.
3. **Advisor widgets do not use the canonical platform by default**, and none read
   `/api/v1/portfolio`. The demo shows legacy data without the envelope, warnings or
   `cache_state`.
4. **Sync-batch review widget always returns 503**, because there is no production stager
   (`IW/sync_batches.py:160-165`). This is a visible error tile in "Documents & Review".
5. **Freshness disagrees across surfaces** (U3, U4). The same account can read "warn" on
   the panel and "hit" on the API, with a third (day-based) scale on the account widgets.
6. **Owner actions have no UI**: consent, pause/resume/disconnect, erasure, rollback,
   auto-publish. All are route-only.
7. **Error and empty-state shapes differ** (E1, E2, N5, section 3.5). Widgets cannot show
   one consistent "not configured / nothing yet / verified empty" state.
8. **Name and timestamp drift** (N1-N4, U2). This shows up when the UI, API and CLI
   outputs are put side by side.
9. **Smaller items:**
   - CLI reason capture and owner binding (U6, U7)
   - `erasure_ledger` text output (U5)
   - `version`/`policy_epoch` duplicate (N6)
   - MCP `fresh_pct` unit (N7)
   - accounts list `hit` on empty
   - MAPI never warns stale
   - activity as-known-at (#1653, already filed)

## 6. Proposed issues (for the lead to file)

| # | Title | Scope | Size | Surface |
|---|---|---|---|---|
| 1 | `fix(mcp): withhold Fidelity-derived portfolio facts from MCP profiles` | Deny `/portfolio/summary`, `performance`, `snapshots` and `/espp/purchases` in `capability_policy.json` regardless of the canonical flag. Add `/espp/` to the withheld set. Add a test that no admitted portfolio tool returns value columns. Ask the owner whether `/pi/*` derived analytics are also denied. | S | MCP |
| 2 | `feat(mcp): PDP status-only tool (connector, freshness, coverage)` | One read-only MCP tool over the D5 allowlist: connection state, blocked reason, freshness class, last retrieval and publication instants, coverage completeness per resource, consent state (no ids), pending approvals count, erasure fence, rolled-back flag. No facts, no account ids. Read from the control plane and MAPI summaries. | M | MCP |
| 3 | `fix(pdp): one freshness rule and vocabulary across API, panel, advisor, metrics` | Read API uses `freshness.classify` (`>=`, adds escalate as a warning). `pm/canonical.py` imports `WARN_AFTER`. Advisor accounts map to the shared vocabulary. MAPI sync-status gets a freshness class and a stale warning. | M | API, UX, MAPI |
| 4 | `feat(workspace): advisor widgets read the canonical read API by default` | Turn on canonical for the demo, show `cache_state` and `warnings[]`, and use one empty-state component for miss, verified-empty, unsupported and not configured. | M | UX |
| 5 | `fix(import-wizard): sync-batch review widget must not 503 without a stager` | Return an empty-state row ("API sync batch staging not enabled") or hide the widget until the stager exists. | S | UX, OWN |
| 6 | `feat(workspace): owner controls UI for consent, pause/resume, disconnect, erasure, rollback` | Owner-console pages over the existing routes, with the CSRF session. Keyboard operable (#1651). | M | UX |
| 7 | `fix(pdp): unify error shape, status codes and timestamp format across routes and CLIs` | Wizard: `{code, message}` with 401 for a bad token, and `Retry-After` on 503. Control-plane `_iso` emits `Z`. Panel normalises the publication instant. One name for last retrieval and last publication. `verified-empty` spelling. `erasure_ledger` JSON output. | M | OWN, CLI, API |
| 8 | `fix(cli): pointer-rollback reason via file (hash) and owner binding for operator CLIs` | Align `pointer_rollback` and `erasure_ledger` with `connector_cli`: `--reason-file`, `IMPORT_WIZARD_OWNER_ID` check, provider choices. | S | CLI |

Not proposed as issues, listed here:
- Remove the auto-publish `version` duplicate (N6).
- MCP ops `fresh_pct` unit (N7; FMP cache, not PDP).
- Accounts-list empty `cache_state`.
- Activity as-known-at reads are already #1653.
- A `/api/v1/portfolio` history-series route: done as `GET /api/v1/portfolio/positions/history` (#1770).

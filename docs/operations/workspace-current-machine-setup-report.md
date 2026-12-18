# Current-machine OpenBB Workspace setup

Date: 2026-11-16.

Tracking: [#1261 ([dev-env] Verify persistent end-to-end local Workspace setup)](https://github.com/rashmijain02/OpenBB/issues/1261).
Owned project: <https://github.com/users/rashmijain02/projects/1>.

## Result and acceptance boundary

The local Workspace application runs, accepts managed login, and connects to
five widget backends exposing **801 widget definitions and 13 app templates**.
Chrome has rendered real AG Grid tables, metrics, Markdown, and Plotly charts
from the reference application. Those are reference/demo data, not a claim
that a live personal portfolio is wired into every widget.

**This is not an all-widgets-working or unattended-startup acceptance.** Two
Portfolio Intelligence Overview charts have a confirmed response-contract
mismatch. Optional provider/agent credentials and excluded hosted assets also
prevent full feature parity. Individual execution of all 801 definitions has
not been attempted.

## Running architecture

All listed host listeners bind to `127.0.0.1`, not a LAN address.

| Component | Endpoint | Purpose |
| --- | --- | --- |
| Workspace frontend | <http://127.0.0.1:1420> | Pinned React/Vite application, displayed in Chrome |
| Workspace backend | <http://127.0.0.1:8000/health> | Dockerized API, SQLite application state, Redis, RQ |
| Standard OpenBB Platform | <http://127.0.0.1:8002> | Provider-backed APIs and generated widget catalog |
| Portfolio backend | <http://127.0.0.1:6902> | Portfolio widgets/apps; intentionally launched with supported `-NoSsl` |
| Portfolio Intelligence | <http://127.0.0.1:6120> | Intelligence and TechTrade widget APIs/apps |
| Reference examples | <http://127.0.0.1:5050> | Owned backend-examples reference application |
| Polymarket | <http://127.0.0.1:5404> | Owned source behind a local, read-only GET/OPTIONS adapter |
| Platform/Portfolio MCP | <http://127.0.0.1:8001/mcp> | Authenticated, provenance-checked `portfolio-read` runtime |
| Workspace MCP | <http://127.0.0.1:8000/mcp> | Separate integrated bridge to the authenticated browser |
| MySQL financial cache | `127.0.0.1:3306` | Restored FMP caches, separate from Workspace's SQLite state |

The supported Workspace Compose project is `openbb-workspace-2110`, with
exactly `redis`, `fastapi`, and `rq_worker`. The experimental PostgreSQL-based
project `openbb-workspace-1261` was stopped; its volumes were not deleted.
It is not the active application database.

The Workspace checkout used by the launcher is
`third_party\workspace`, pinned at
`c373557b4b7ba6620f516085cdf675bb6a21921c`. Sibling clones are separate
checkouts, not aliases of their corresponding submodules.

## Connected catalogs

| Saved connection | Widgets | App templates |
| --- | ---: | ---: |
| OpenBB Platform Local | 641 | 7 |
| Portfolio Local | 17 | 1 |
| Portfolio Intelligence Local | 61 | 3 |
| Widget Reference Examples | 70 | 1 |
| Polymarket Local | 12 | 1 |
| **Total** | **801** | **13** |

All five connections were added/tested through the real connector UI and
observed again after a full page reload. Catalog discovery is not equivalent
to having credentials, subscriptions, data, or a tested rendering path for
every widget.

The Platform templates are Example FRED App, Example BLS App, CFTC Commitment
of Traders, FOMC Documents, Federal Reserve System - Stats & Indicators,
IMF Explorer, and The United States Congress. Intelligence provides Overview,
Terminal, and Techtrade Trading Desk. Portfolio, the reference backend, and
Polymarket each provide one app.

The reference application includes Types, Settings, Input Params, Grouping,
AgGrid, Plotly, Highcharts, Vega-Lite, Input Form, TradingView, Omni SQL Python,
Sparkline, Live Grid, and YouTube tabs. Listing a tab does not certify every
example on that tab.

## Environment and data

- Host Python: `.venv_portfolio`, Python 3.12.15, with editable OpenBB packages.
  Python dependency integrity passed `pip check`.
- Workspace uses Docker's Linux engine and its locked container dependencies;
  its host frontend packages were installed from the frozen Bun lock.
- Bun 1.4.4 and Node 24.20.0 are installed. One restart exposed a stale CLI
  process PATH that did not contain Bun's registered Windows user directory.
  Refreshing the process from the registered user PATH, then rerunning the
  unchanged supported launcher, recovered the stack.
- Local MySQL 8.4.9 was initialized and restored from `Z:\DBBackup`, because
  the former MySQL endpoint was unreachable.
- `openbb_fmp_cache` contains 78 restored tables; `openbb_fmp_cache_test`
  contains 107. The final authenticated probe confirmed the latter is active.
  `FMP_CACHE_TEST_MODE=true`; automatic database creation is disabled.
- FMP and FMP-cached credentials are configured. The final authenticated FMP
  probe returned HTTP 200. No financial rows were printed for the DB check.
- FRED, BLS, Congress, and EIA credentials are not configured. Their presence
  in an app/widget catalog must not be interpreted as readiness.

Credentials remain in ignored or restricted local files. This report does
not contain their values. MySQL was not exposed to the LAN or Docker network.

## Browser and API evidence

| Check | Observed result |
| --- | --- |
| Supported Workspace verifier | Passed exact services, loopback listeners, health, managed login, CORS, and source state |
| Chrome authentication | Successful; operator personally reviewed and accepted terms |
| Saved connections | Five visible; persisted after reload and the controlled Workspace restart |
| Reference table | 19 visible AG Grid rows in the final run; persisted after reload |
| Reference metric and Markdown | Visible in the Types tab |
| Reference Plotly charts | Three chart elements and six plotted traces; persisted after reload |
| Reference local-image example | HTTP 200 after correcting its launch working directory |
| Live FMP quote request | HTTP 200 with one result in the earlier endpoint smoke check |
| TechTrade sectors | HTTP 200 with 11 results in the earlier endpoint smoke check |
| Explicit demo X-Ray | HTTP 200 with six synthetic sector rows; its chart does not render |
| Platform/Portfolio MCP | Anonymous request rejected; authenticated initialization and tool discovery succeeded |
| Integrated Workspace MCP | Browser companion connected; SDK initialization, discovery of 18 tools, and read-only `get_workspace_snapshot` succeeded |
| MySQL/FMP final probe | Authenticated MySQL metadata check and FMP HTTP 200 |
| Controlled Workspace restart | Supported stop/run/test completed without data reset or credential rotation, after PATH recovery |

Chrome was left open on the saved reference app's Plotly tab:
<http://127.0.0.1:1420/app/b6f8fcf4-cfba-45d2-9d0f-388769d7470a>.
Its Types tab demonstrates the tables, metrics, and Markdown.

The reference backend was also restarted independently. Its local image
sample requires the reference-backend working directory. Seven reference
sparkline definitions needed a runtime-only empty `customFormatter` default
to satisfy the pinned connector schema. Neither adjustment changed the
pinned Workspace source or the owned reference source.

The supported verifier's managed Pro login invalidates a prior browser Pro
session. Chrome recovered by logging in again. Workspace MCP checks use the
existing short-lived-token wrapper with a separate Excel-source automation
session, rather than invalidating the browser session.
The MCP acceptance used the installed SDK's transport negotiation, not a bare
JSON POST, and the wrapper successfully cleaned up its short-lived token.

## Confirmed product/source limitations

1. **Intelligence chart response mismatch.** The Overview widgets
   `pi_xray_sector` and `pi_brinson_attribution` declare `type: chart`.
   Their endpoints return row arrays, whereas the pinned Workspace
   `Chart.tsx` expects a Plotly figure containing a nonempty `data` array.
   The frontend fetch succeeds but never mounts the chart. These are not
   blank AG Grid tables, a MySQL outage, or evidence of an AG Grid license
   failure. A source-level chart-contract fix remains necessary.
2. **Demo/stub semantics.** X-Ray's `account_id=demo` is synthetic. The
   attribution endpoint uses a checked-in reference fixture. What-If
   explicitly identifies itself as a preview stub; its visible Markdown
   does not establish a working analytics or order-execution integration.
3. **Excluded source assets.** TradingView Advanced Charts/UDF assets and
   hosted OpenBB AI are not included. The UDF bundle request returns 404.
   Licenses and missing hosted dependencies were not bypassed.
4. **Optional discovery and samples.** Reference/Polymarket `agents.json`
   probes return 404 because those services do not advertise agents.
   External app thumbnails can fail CORS. The reference
   `markdown_widget_with_error_handling` deliberately returns HTTP 500.
   These are distinct from a failed Workspace health check.
5. **No universal subscription claim.** Provider keys and commercial data
   entitlements can still limit individual endpoints. Neither all widgets
   nor all external chart/iframe examples have been exercised.

Relevant source evidence for the chart blocker:
`openbb_platform\extensions\portfolio_intel\openbb_portfolio_intel\widget_backend\main.py`
(`xray_sector`, `attribution`), the adjacent `widgets.json`, and
`third_party\workspace\terminalpro\src\components\Widgets\Chart.tsx`
(`getChartWidgetData`, `handleCallback`).

## Owned repository inventory and setup decisions

The investigation checked the authenticated GitHub owner `rashmijain02`,
inventoried 50 owned remote repositories, and identified 29 local sibling
repository checkouts. Principal relevant READMEs and important source pins
were reviewed; this is not a full implementation audit of every repository.

| Repository or group | Role and decision |
| --- | --- |
| `OpenBB` | Main Platform, Portfolio, Intelligence, TechTrade, and MCP runtime |
| `workspace` | Workspace application source; launch the pinned submodule, not a second sibling UI |
| `backends-for-openbb` | Reference backend enabled, with 70 definitions and its onboarding app |
| `openbb-polymarket` | Enabled as public/read-only widgets; no order or trading actions exposed by the adapter |
| `openbb-workspace-bench` | Simulator/certification tooling, not a widget backend or live-browser substitute |
| `agents-for-openbb`, `adk-python` | Agent examples/framework; not blindly launched as widget servers |
| `agent-rita`, `dexter` | Agent integrations; not configured as active local agents |
| `openbb-nixtla-app` | Optional forecasting app; needs Nixtla and relevant data-provider credentials; forecasting can spend credits |
| `openbb-rag-financial-research-agent` | Optional RAG integration; needs model/embedding configuration and vector ingestion |
| `copilot-api`, `copilotmem`, `headroom` | Optional model/proxy/memory infrastructure; not required for the demonstrated core widgets |
| `FinanceToolkit`, `pandas-ta-classic`, `pynecore` | Analytics/runtime libraries consumed by extensions, not independent Workspace servers |
| `fmp-py`, `Financial-Modeling-Prep-MCP-Server`, `fmp-mcp-server`, `FinRobot` | Alternative FMP/MCP/agent integrations; not redundantly exposed as additional widget backends |
| `edgartools`, `openfigi-api`, `awesome-quant` | SEC/identifier/reference resources |
| `lightweight-charts` | Charting library, not a turnkey server |
| `zipline-reloaded`, `qlib` | Research/backtesting libraries, not needed to start this UI |
| `codebase-memory-mcp`, `beads` | Development tooling, not product widget backends |

No missing provider or LLM credentials were fabricated. No unrelated server
was started merely because a repository existed.

## Operation, recovery, logs, and persistence

From the OpenBB repository root, in PowerShell with Docker's
Linux engine running and the installed Bun visible on PATH:

```powershell
.\scripts\test_self_hosted_workspace.ps1
```

For an already configured but stopped Workspace:

```powershell
.\scripts\run_self_hosted_workspace.ps1
.\scripts\test_self_hosted_workspace.ps1
```

For the optional SitePing integration added on November 18, start its service
first and add `-SitePing` to the run command in these restart examples.
See the addendum below; the default run does not enable feedback.

For an intentional controlled Workspace restart:

```powershell
.\scripts\stop_self_hosted_workspace.ps1
.\scripts\run_self_hosted_workspace.ps1
.\scripts\test_self_hosted_workspace.ps1
```

Do not rerun setup as a status check or ordinary restart: it rotates managed
credentials. Do not edit the generated Workspace environment/PID/secret files
or substitute raw Compose/Bun commands for the checked-in operational scripts.

Portfolio and Intelligence retain their supported launchers:

```powershell
.\scripts\run_portfolio_backend.ps1 -SkipInstall -NoSsl -Port 6902
.\scripts\run_widget_backend.ps1
```

The current auxiliary host services use private runtime helpers under
`%LOCALAPPDATA%\OpenBB-dev\workspace-stack`. Its `host_services.py` loads the
ignored host configuration without printing it; `polymarket.ts` provides the
read-only loopback adapter. Service logs are the named `*.log` files there.
Workspace's supported frontend logs are under
`.dev-cycle\workspace-2110`; MySQL's private configuration/data are under
`%LOCALAPPDATA%\OpenBB-dev\mysql`.

Synthetic/reference browser evidence is private and untracked:
`browser-evidence.json`, `workspace-reference-tables.png`, and
`workspace-reference-charts.png` in the same private runtime directory.
The dedicated Chrome profile is not an exportable setup artifact: do not
inspect or copy its cookies, sessions, or profile contents.

Host services are detached from this CLI session, but **no Windows service,
scheduled sign-in startup, full-machine reboot acceptance, or automatic log
rotation was installed**. Saved application state survives the tested
Workspace restart; that does not mean every service auto-starts after logoff
or reboot. Auxiliary all-stack startup/recovery is not yet a checked-in,
single-command operation. This remains an explicit operational gap.

## Change and publication boundary

No pinned Workspace source was edited, no broad process termination or data
reset was performed, and no existing unrelated working-tree changes were
reverted. Private runtime helpers/configuration and this report are local.
There was no commit, push, PR creation, or merge. GitHub progress tracking
targets only `rashmijain02/OpenBB` and the owned project.

The setup tracker remains open because full widget compatibility and
unattended startup acceptance are incomplete.

## Addendum: local SitePing feedback, 2026-11-18

Tracking:
[#1262 ([dev-env] Add local SitePing feedback and triage inbox to Workspace)](https://github.com/rashmijain02/OpenBB/issues/1262).

The owned sibling `SitePing` checkout now supplies an authenticated,
loopback-only feedback service at <http://127.0.0.1:1425>. Workspace was
restarted through the supported stop/run/test flow with the new opt-in
`-SitePing` flag. Its parent-owned Vite overlay injects the widget and proxies
the feedback API without editing the pinned Workspace submodule. The normal
launcher path remains unchanged.

A dedicated Chrome window was opened with Workspace and the unlocked inbox.
Use the bottom-left SitePing button, choose the annotation/pencil action,
drag over a broken area, describe the problem, and send. Triage reports in
the inbox. One clearly labeled synthetic acceptance report was resolved and
left as a local example.

Verified acceptance:

- Actual mouse/keyboard annotation submission in the production widget,
  with one persisted anchor and no screenshot or diagnostics.
- Inbox display and status resolution through the real UI.
- Full page reload, then an independently stopped/restarted SitePing service:
  the report, annotation, resolved state, authenticated session, and inbox UI
  survived.
- Protected runtime directory and exact loopback listener.
- Two focused API tests and ten focused launcher tests passed; targeted
  Biome, PowerShell syntax, browser-script syntax, and whitespace checks passed.
- The authoritative Workspace verifier passed after enabling the overlay,
  before the final browser login.

The integration's operator instructions are in the sibling checkout at
`SitePing\integrations\openbb\README.md`. Its service entry point is
`SitePing\scripts\start-openbb.ps1`; `bun run openbb:open` from SitePing opens
the dedicated Chrome profile and unlocks both local applications without
printing credentials. Close that dedicated Chrome window before reopening
it with the launcher.

Feedback, the private access key, sanitized service log, and dedicated Chrome
profile stay under `%LOCALAPPDATA%\OpenBB-dev\siteping`, outside Git.
Screenshots, console/network diagnostics, webhooks, and GitHub autosync are
disabled. The server strips automatic DOM text and URL queries/fragments
before persistence, but the stock widget's failed/offline retry queue can
retain anchor text in browser localStorage before server redaction. Avoid
annotating sensitive content or including secrets in a report.

SitePing and Chrome were left running, but no unattended Windows startup was
installed. Source changes remain local and uncommitted in both owned
checkouts; no push, PR, merge, or upstream publication occurred. The original
all-widgets and unattended-startup limitations above are unchanged.

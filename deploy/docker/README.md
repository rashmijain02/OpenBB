# Docker stack

Runs the OpenBB portfolio services, the pinned OpenBB Workspace and a local
CI runner on the Docker host (Ubuntu 24.04, Docker 29, Compose v5), a shared
host on the LAN. Plan and owner decisions: the 2026-12-01 Docker-host
proposal (local file, not in the repo).

Everything here is named `openbb-*` (compose project `openbb`). Nothing
in these scripts stops, prunes or removes Docker objects that are not
ours. Never run `docker system|volume|network prune` on the Docker host.

## Services

| Service | Container | Host port | Gateway route | Needs | Health |
|---|---|---|---|---|---|
| HTTPS gateway (Caddy) | `openbb-gateway` | **443, 80 (LAN)** | - | - | admin API `/config/` |
| OpenBB REST API | `openbb-api` | 6900 | `/openbb` | - | `GET /widgets.json` |
| Portfolio API | `openbb-portfolio-api` | 6902 | `/portfolio-api` | DB, LLM | `GET /widgets.json` + DB login + LiteLLM `/v1/models` |
| Portfolio Intelligence UX | `openbb-portfolio-intel-ux` | 6120 | `/intel` | DB | `GET /health` + DB login |
| Jobs worker | `openbb-jobs-worker` | - | - | DB | worker process + DB login |
| MCP server (streamable HTTP) | `openbb-mcp-server` | 8001 | `/mcp` | DB | `/mcp` answers + DB login |
| Advisor UX demo (synthetic) | `openbb-advisor-demo` | 6130 | `/advisor-demo` | LLM | `GET /health` |
| Document import wizard (#1488) | `openbb-import-wizard` | 6140 | `/import` | evidence store | `GET /health` (store writable) |
| In-app feedback, SitePing (#1490) | `openbb-siteping` | 6150 | `/feedback` | feedback store, LAN Gitea | `GET /health` |
| Workspace frontend | `openbb-workspace` | 1420 | `/` | - | nginx `/health` |
| Workspace backend | `openbb-workspace-backend` | 1421 | `/api/workspace` | - | `GET /health` |
| Workspace RQ worker | `openbb-workspace-worker` | - | - | - | worker process |
| Workspace Redis | `openbb-workspace-redis` | - (internal) | - | - | `redis-cli ping` |
| LLM relay | `openbb-llm-relay` | - (gateway only) | - | PC tunnel | `nc -z <gateway> 14000` |
| Local CI runner (profile `ci`) | `openbb-ci-runner` | - | - | - | git, uv, `/ci` writable |
| SnapTrade connector worker (profile `snaptrade`, #1564; off by default) | `openbb-snaptrade-worker` | - (no port) | - | DB (`pdp_sync_writer`), SnapTrade API | health file + exit status |

Only the gateway listens on the LAN (443, plus 80 which only redirects to
HTTPS). Every other host port binds `127.0.0.1` on the Docker host (for the
seed script and on-host debugging). Escape hatch: `OPENBB_EXPOSE_HTTP=1` (in
the environment or `generated.env`) makes `compose.sh` publish them on
`0.0.0.0` again; then run `remote.sh up`. Every service has
`restart: unless-stopped` and a healthcheck.

No service writes an access log: uvicorn runs with `--access_log false` /
`--no-access-log` (openbb-api, portfolio-api, portfolio-intel-ux,
workspace-backend) and the Caddyfile has no `log` directive, because the
gated portfolio routes take `owner` / `account` as query parameters (#1486).
Errors are still logged.

## HTTPS gateway and the local CA (#1486)

`https://$OPENBB_PUBLIC_HOST/` is the single entry point
(`gateway/Caddyfile`). Routes are path-based; each prefix is stripped before
proxying, so the backends are unchanged. WebSocket and SSE (agent
streaming) pass through. The Workspace frontend gets
`WORKSPACE_BACKEND_URL=https://$OPENBB_PUBLIC_HOST/api/workspace`, and
`init_secrets.py` re-syncs `FRONTENDURL`, `SELFURL`, `PROURL` and
`BACKEND_CORS_ORIGINS` in `workspace/backend.env` to the HTTPS origin on
every run (the secrets in that file are left alone). The backend refuses
requests without an allowed `Origin`, which browsers omit on same-origin
GETs, so the gateway adds `Origin: https://$OPENBB_PUBLIC_HOST` only to
`/api/workspace` requests the browser marks `Sec-Fetch-Site: same-origin`.

TLS comes from Caddy's private local CA (`tls internal`). Its key lives only
in the `openbb-gateway-data` volume (backed up with the other volumes, never
in the repo). After every start `remote.sh` copies the PUBLIC root
certificate to `~/openbb-env/gateway/openbb-local-ca.crt`. Copy it to each
device (`scp openbb-host:openbb-env/gateway/openbb-local-ca.crt .`) and trust
it:

- **Windows**: double-click the file > Install Certificate > Current User >
  "Place all certificates in the following store" > *Trusted Root
  Certification Authorities*. Or in PowerShell:
  `Import-Certificate -FilePath openbb-local-ca.crt -CertStoreLocation Cert:\CurrentUser\Root`.
  Chrome and Edge use this store; Firefox needs
  `security.enterprise_roots.enabled=true` or its own import (Settings >
  Certificates > Authorities > Import).
- **macOS**: open the file in Keychain Access (login keychain), double-click
  "OpenBB Local CA Root", Trust > *Always Trust*. Or:
  `security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db openbb-local-ca.crt`.
- **iOS / iPadOS**: AirDrop or mail the file, then Settings > *Profile
  Downloaded* > Install; then Settings > General > About > Certificate Trust
  Settings > turn on full trust for "OpenBB Local CA Root".
- **Android**: Settings > Security > Encryption & credentials > Install a
  certificate > *CA certificate*, then pick the file. Chrome trusts user CAs;
  some other apps do not.

Each device must resolve `$OPENBB_PUBLIC_HOST` to the Docker host (LAN DNS).
Check from the PC:
`curl --cacert openbb-local-ca.crt https://$OPENBB_PUBLIC_HOST/api/workspace/health`.
Windows curl (Schannel) also needs `--ssl-no-revoke`: the private CA
publishes no revocation list. The chain is still verified.

A service whose DB or LLM is not reachable yet keeps running and reports
**unhealthy** with a `WAITING ...` reason (secrets not filled in, host
unreachable, or login refused). Docker only restarts on exit, so this does
not crash-loop. `status.sh` shows these as `waiting`.

SitePing (1425) is not deployed: see "Not deployed" below.

## Layout on the Docker host

| Path | Disk | Contents |
|---|---|---|
| `~/openbb-env/src/<sha>/` | SSD | extracted releases (last 3 + previous) |
| `~/openbb-env/current` | SSD | symlink to the running release |
| `~/openbb-env/secrets.env` | SSD | owner secrets, mode 600 (template until filled in) |
| `~/openbb-env/generated.env`, `workspace/` | SSD | generated stack secrets, mode 600 |
| Docker volumes `openbb-data`, `openbb-workspace-data`, `openbb-workspace-redis` | SSD | `jobs.db`, `user_settings.json` (`/data/.openbb_platform`), Workspace SQLite DB and saved state |
| `/mnt/data1/openbb-releases/` | data1 | release tarballs (last 10) |
| `/mnt/data1/openbb-backups/` | data1 | `nightly-*` (last 7) and `pre-deploy-*` (last 10) volume snapshots |
| `/mnt/data1/openbb-ci/` | data1 | CI trees, work repos, caches, logs |
| `/mnt/data2/openbb-evidence/` | data2 | import wizard evidence store (#1488): `inbox/`, `quarantine/`, `originals/` (sha256-named, read-only), `receipts/` (immutable JSON), `staging/` (wizard state + publish sandbox); every dir mode 700, created by `remote.sh` without sudo |
| `/mnt/data2/openbb-erasure/` | data2 | erasure tombstone ledger (#1580, #1637): `erasure.ledger`, owned by uid 1000, mode 700; created **by the owner** (below), never by `remote.sh`, never in `backup.sh` |

**Create the erasure ledger directory before the first `docker compose up`**
(`remote.sh up` or a deploy). The import wizard (read-write) and the SnapTrade
worker (read-only) bind-mount it; if it does not exist, Docker creates it
owned by root and the wizard (uid 1000) cannot write the ledger, so erasure and
every SnapTrade job fail closed:

```bash
sudo install -d -o 1000 -g 1000 -m 0700 /mnt/data2/openbb-erasure
```

If Docker already created it as root: `sudo chown 1000:1000
/mnt/data2/openbb-erasure && sudo chmod 0700 /mnt/data2/openbb-erasure`, then
restart the import wizard.

## Secrets

`~/openbb-env/secrets.env` is created as a template with `CHANGE_ME`
placeholders. The owner fills it in **on the Docker host** (never copy it
anywhere, never commit it):

- `FMP_API_KEY`, `FMP_CACHED_API_KEY`
- `DB_HOST=<db-host-ip>`, `DB_PORT=3306`, `DB_USER=fmp_user`, `DB_PASSWORD`,
  `DB_NAME=openbb_fmp_cache_test`
- `LITELLM_API_KEY` (master key) and the same value as
  `COPILOT_PROXY_API_KEY`. The base URLs are NOT set here: compose sets
  `LITELLM_BASE_URL` / `COPILOT_PROXY_BASE_URL` to the relay
  (`http://<openbb-net gateway>:14000`, with `/v1` for the copilot one), and
  `init_secrets.py` drops any stale base-URL lines from `runtime.env`

Then apply them:

```bash
ssh openbb-host ~/openbb-env/current/deploy/docker/remote.sh up
```

`secrets.env` stays the only file the owner edits. On every deploy and
`remote.sh up`, `init_secrets.py` derives from it, mode 600, never
committed:

- `~/openbb-env/secrets/{db_password,fmp_api_key,fmp_cached_api_key,litellm_api_key,copilot_proxy_api_key}`,
  mounted into the containers as compose `secrets:` (`/run/secrets/<name>`);
- `~/openbb-env/runtime.env`: all other (non-secret) keys, used as `env_file`.

So `docker inspect` shows no secret values. Containers get `NAME_FILE`
variables; `openbb-entrypoint` exports the real `DB_PASSWORD`, `FMP_API_KEY`,
`FMP_CACHED_API_KEY`, `LITELLM_API_KEY` and `COPILOT_PROXY_API_KEY` into the
app process (OpenBB reads them from the environment), and
`openbb-healthcheck` reads the files itself. `PI_WIDGET_BACKEND_TOKEN` follows
the same pattern (#1484): `init_secrets.py` copies it from `generated.env` to
`secrets/pi_widget_backend_token`, which compose mounts only into
portfolio-intel-ux, mcp-server and advisor-demo. `generated.env` itself is
read on the host only (by `compose.sh` and the deploy helpers) and is no longer
an `env_file`, so put any setting a container needs in `secrets.env`, not
`generated.env`. `workspace/backend.env` still uses `env_file` (#1788).

portfolio-api only (#1486): `init_secrets.py` generates
`secrets/portfolio_api_token` once (like `PI_WIDGET_BACKEND_TOKEN`) and compose
mounts it into that one service as `PORTFOLIO_API_TOKEN_FILE`. Owners,
accounts and raw holdings (`/portfolio/get_owners`, `get_accounts`,
`positions`, `allocation`, `cost_basis`, `tax_summary`) answer only requests
that carry `Authorization: Bearer <that token>`; everyone else gets 403. The
service also sets `OPENBB_MAP_DB_TO_MYSQL=1`, so the entrypoint maps `DB_*`
(password from the `db_password` secret) onto the `MYSQL_*` names
`openbb_portfolio/db.py` reads.

portfolio-intel-ux (#1494): the PI account widgets resolve the owner's real
accounts by calling portfolio-api over the compose network
(`PI_PORTFOLIO_API_URL=http://portfolio-api:6902`, `GET /portfolio/positions`)
with the same `secrets/portfolio_api_token`, mounted read-only as
`PORTFOLIO_API_TOKEN_FILE`. portfolio-intel-ux gets no `MYSQL_*` mapping and
never reads the database itself. A timeout, an HTTP error or a missing token
makes the widgets report "unavailable" (never the demo account).

Optional `PI_PRINCIPAL_ACCOUNTS_HOST_FILE` (host secret, not generated): path
of a file listing the principal's account names, comma or newline separated.
Compose mounts it at `/run/secrets/pi_principal_accounts` and sets
`PI_PRINCIPAL_ACCOUNTS_FILE`; only those accounts are then visible and any
other name answers 403. If the variable is unset, `/dev/null` is mounted, the
file variable stays empty and all of the owner's accounts are allowed. A set
but unreadable file fails closed (nothing visible).

## LLM access: reverse tunnel + relay

LiteLLM stays loopback-only (127.0.0.1:4000) on the owner's PC. Nothing on
the LAN can reach it directly:

```text
openbb containers --> <gateway>:14000 (openbb-llm-relay, host network, socat)
  --> <docker-host> 127.0.0.1:14000 (tunnel end) --ssh -R--> PC 127.0.0.1:4000
```

- The PC keeps `ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30
  -o ServerAliveCountMax=3 -R 127.0.0.1:14000:127.0.0.1:4000 <docker-host>` open.
  `windows/install-llm-tunnel.ps1` (PowerShell 7, no admin) registers the
  per-user Scheduled Task "OpenBB LLM tunnel": hidden, at logon and every 5
  minutes, never two instances, reconnect loop with backoff
  (`windows/run-llm-tunnel.ps1`). Log: `%LOCALAPPDATA%\OpenBB\llm-tunnel.log`.
  The installer copies the runner to `%LOCALAPPDATA%\OpenBB\llm-tunnel\` and
  registers that copy (#1484), so the task survives deleting the checkout or
  worktree it was installed from; re-run the installer to pick up a new
  runner. `-Uninstall` removes the task and the copy.
  Options: `-SshHost`, `-RemotePort 14000`, `-LocalPort 4000`, `-Status`,
  `-Uninstall`. It never starts, stops or restarts LiteLLM.
- sshd on the host has no GatewayPorts and there is no sudo, so the tunnel end
  exists only at the host's 127.0.0.1:14000. Port 14000 avoids 4000, which the
  other stack on that host uses for its own LiteLLM.
- `llm-relay` (`alpine/socat`, pinned tag, `network_mode: host`) listens only
  on the `openbb-net` gateway address and forwards to 127.0.0.1:14000.
- `openbb-net` is pinned to `OPENBB_NET_SUBNET` / `OPENBB_NET_GATEWAY`
  (defaults 192.168.48.0/20 and 192.168.48.1, matching the live network) so
  the relay knows the address to bind. Compose may treat the added IPAM config
  as a network change and recreate `openbb-net` plus the `openbb-*` containers
  attached to it (this project only; volumes are kept and the pre-deploy
  snapshot is taken first).
- With the tunnel down, services that need the LLM report `WAITING for LLM
  access ... LLM tunnel not connected (start the PC tunnel task)` and recover
  by themselves when it returns.

## Deploy gate

`waiting` health is accepted after a deploy only while `secrets.env` still
contains `CHANGE_ME` (first-time setup). Otherwise any `waiting`,
`unhealthy`, `auth-failed` or stopped service makes `deploy.sh` exit non-zero
and print `FAILED: <service> is <state>: <reason>`. A reachable DB or LLM that
refuses the credentials reports `AUTH_FAILED` and is never `waiting`.
Images are built before `current` moves, so a failed build leaves the
running release untouched; an ERR trap prints the rollback command.

Self-checks: `python -m pytest deploy/docker/tests` (settle logic, secret
rendering; also runs `shellcheck` when installed).

`init_secrets.py` also generates, once, the widget backend token
(`generated.env`) and the Workspace backend secrets and admin login
(`workspace/`). They survive redeploys. The Workspace admin login is in
`~/openbb-env/workspace/admin-credentials.json` on the Docker host.

## Workspace backends (seed)

A fresh Workspace has no backend connections, so it shows no apps.
`seed_workspace.py` fixes that. `remote.sh install`, `rollback` and `up` run
it after the health wait; run it by hand with `remote.sh seed`. It is
idempotent and a failure is only a warning.

The pinned Workspace stores backend connections as `ApiSource` rows in its
SQLite DB (volume `openbb-workspace-data`), written with
`POST /pro/data-connectors/api-source/{uuid}`. The browser fetches each
saved backend's `widgets.json` and `apps.json` itself, so the apps appear on
the Apps page; opening one creates its dashboard.

The seed logs in as the admin from `workspace/admin-credentials.json` with
the `excel` login source (so the browser session survives), and saves:

| Connection | URL (as the browser sees it) | Header |
|---|---|---|
| OpenBB Platform | `https://$OPENBB_PUBLIC_HOST/openbb` | - |
| Portfolio | `https://$OPENBB_PUBLIC_HOST/portfolio-api` | `Authorization: Bearer <secrets/portfolio_api_token>` |
| Portfolio Intelligence | `https://$OPENBB_PUBLIC_HOST/intel` | `Authorization: Bearer $PI_WIDGET_BACKEND_TOKEN` |
| Advisor Demo (synthetic) | `https://$OPENBB_PUBLIC_HOST/advisor-demo` | `Authorization: Bearer <secrets/advisor_demo_token>`, `X-OpenBB-Feedback-Token: <secrets/siteping_reporter_token>` |

It also registers the advisor demo's sidebar agent (`agents.json` at the same
URL) as a custom agent with `PUT /pro/custom-copilot`, with the same bearer
header (the browser sends a holder's headers on `agents.json` and every
query); a holder with the same URL but other headers is updated in place.
The browser refreshes the agent list from `agents.json` on every load.

**Advisor demo access (PR #1491).** Every advisor-demo route except
`/health` needs `Authorization: Bearer <secrets/advisor_demo_token>`
(fail closed: 503 without a configured token, 401 without a bearer, 403 for
a wrong one). A saved dashboard keeps a copy of each widget's request
headers from when it was placed, so the seed also gives the admin's owned
dashboards' widgets of a header-gated backend that backend's current
headers (counts only are printed). `/v1/query` (which spends the LiteLLM key) also allows
`ADVISOR_DEMO_QUERY_PER_MINUTE` requests per client and minute (default 20;
one question is usually two requests) and bodies up to
`ADVISOR_DEMO_MAX_BODY_BYTES` (default 2 MiB). The model's Markdown is
sanitized before it streams: no images, no raw HTML, and links only to this
origin (others become plain text). The gateway also sends
`Content-Security-Policy: img-src 'self' data: blob:; base-uri 'self'` on the
Workspace frontend, so nothing rendered there can load an image from
another host.

A backend whose `widgets.json` does not load within 120 s is skipped and
reported. A connection with the same URL is reused; one that it did not
create is updated in place only if its name or header differs. A
connection or agent still saved under the old plain-HTTP URL
(`http://$OPENBB_PUBLIC_HOST:<port>`) is moved to the gateway URL in place
(same UUID). Other connections are never touched. Saved dashboards store
each widget's absolute backend URL, so the seed also rewrites the admin's
owned dashboards that still contain an old `http://$OPENBB_PUBLIC_HOST:<port>`
URL to the gateway URL (counts only are printed). A browser tab left open
from before the switch can save its old copy back; reload such tabs. No credential or token is printed.

CORS: behind the gateway the browser calls every backend same-origin.
openbb-api and portfolio-api allow any origin (no credentials);
portfolio-intel-ux allows exactly `https://$OPENBB_PUBLIC_HOST` plus the
escape-hatch origins `http://$OPENBB_PUBLIC_HOST:1420` and
`http://$OPENBB_PUBLIC_IP:1420` (`PI_WIDGET_BACKEND_ALLOWED_ORIGINS`), and so
does advisor-demo (`ADVISOR_DEMO_ALLOWED_ORIGINS`).

## Advisor UX demo (`advisor-demo/`)

A standalone FastAPI app with its own small image (FastAPI + uvicorn only):
synthetic data for a fictional household, three apps (#1487): "Personal
Financial Advisor" (Advanced tabs behind a switch), "Trading Intelligence"
(paper only) and "Portfolio Manager" (Group-by pivot; walled-off Trading
Accounts with a read-only IBKR mirror (not connected)). Each app places the real widgets
of the other backends where one exists and "MOCK — not built yet" widgets for
the gaps. The sidebar agent (#1489) answers with a real model through the
owner's LiteLLM proxy (`LITELLM_BASE_URL` relay, key from the
`litellm_api_key` secret; model `ADVISOR_AGENT_MODEL`, default
`claude-sonnet-5.5`). It is read-only, cites the widgets it used (`[n]`
references validated against the widgets sent), labels "MOCK" widget numbers,
never sees the import preview, and truncates large tables to a budget
(`ADVISOR_AGENT_CONTEXT_CHARS`, `ADVISOR_AGENT_MAX_ROWS`) and says so. There is
no other hosted fallback: if the proxy is down the sidebar shows an error. Logs
hold only model, status, token counts and latency. `ADVISOR_AGENT_MODE=mock`
(exported before `./compose.sh`) switches to canned answers labelled "DEMO
(mock) assistant" for offline demos. The service has no DB and no provider
access. Tests:
`python -m pytest deploy/docker/advisor-demo/tests -q`. The seed checks that
the backend publishes the three apps, and reports (never changes or deletes)
saved dashboards that still hold an older app layout; on such a dashboard the
header shows "Older layout: open current", which opens a dashboard with the
current layout.

A dashboard with the current tabs that still holds retired or moved widgets
(#1533, widget fingerprint in `layoutManifest.json`) shows "Outdated widgets:
migrate" in the header. After a confirm it rebinds those widgets with
Workspace's own `createSourceWidget` (current params, `$currentDate` defaults,
state), joins them to the template's parameter groups (for example the header
`as_of` group) and drops the ones no backend serves. It only rebinds widgets
this deployment's own backend served (or a backend's earlier gateway prefix);
widgets from other connections, direct URLs or other instances are left
untouched, and a rebound widget whose id is unchanged keeps its name, title
and param values. This button is the only migration path:
`seed_workspace.py --report-dashboards` lists each outdated dashboard (by id)
with its planned rebinds and drops and writes nothing.
`--migrate-dashboards` is a deprecated alias that prints a note and reports.

The Workspace frontend is built with the copilot panel enabled
(`VITE_AI_COPILOT_ENABLED=true`, OpenBB's hosted copilot off), so custom agents
show in the right-side panel. The browser loads its agent list at login: after
the seed first registers an agent, log out and in again (or press Refresh on
AI > AI Agents) to see it.

## Document import wizard (#1488)

`portfolio_utils.import_wizard` (in `openbb_platform/tools/portfolio_utils`,
next to the Fidelity parser and tables it reuses) runs as its own service on
the platform image, as the non-root `openbb` user. Workspace connection
"Document Import" (`https://$OPENBB_PUBLIC_HOST/import`, its own
`widgets.json`) carries the bearer token from
`secrets/import_wizard_token`. Its widgets are placed on **Personal Financial
Advisor > Documents & Review** (wizard and preview first, linked by an
"Upload" group, then quarantine, duplicates and history, then the review
widgets); the backend serves no app of its own. The preview is hidden from the
AI sidebar (`disableRetrievalForCopilot`, and the advisor agent never requests
it); the sidebar sees the wizard state and receipts. Steps: choose institution / type / owner,
upload, validate (quarantine), hash + duplicates, extract, preview, accept
(one transaction + immutable receipt + content-addressed original).

- **Connector controls (#1558).** `/import/owner/session` and
  `/import/connectors/...` need the bearer token plus an owner session:
  POST the value of `secrets/import_wizard_owner_secret` (generated by
  `init_secrets.py`, distinct from the widget token, never in a Workspace
  connection) and send the returned CSRF token as `X-CSRF-Token`. Set
  `IMPORT_WIZARD_OWNER_ID=<owner uuid>` in `secrets.env`; while it is empty,
  owner login answers 503. Failed logins lock out per client (the gateway's
  `X-Forwarded-For` is trusted, nothing else). Consent stays in memory until
  `openbb_portfolio` exists.
- **Publish target.** Default `sandbox`: a SQLite copy of the tables in
  `staging/sandbox-publish.sqlite`. Live publishing is a switch the owner
  flips: first create `bank_transactions` with
  `python -m portfolio_utils.import_wizard.migrate_bank_transactions --database <db>`
  (dry run; add `--apply` to execute), then add
  `IMPORT_WIZARD_PUBLISH_TARGET=mysql` and `IMPORT_WIZARD_MYSQL_DATABASE=<db>`
  to `secrets.env` and run `remote.sh up`. The service uses the stack's
  `DB_*` settings and `db_password` secret.
- **Upload in Workspace.** Native form params post JSON only, so overlay
  patch `0002-import-upload.patch` adds a file picker for inputs with role
  `importFile` and sends `widget_params` for forms with role
  `includeWidgetParams` (see `workspace-patches/README.md`).
- **Privacy.** Only the importers read raw files; logs carry ids, states,
  counts and hashes. The preview widget sets `disableRetrievalForCopilot`.

## In-app feedback (#1490)

`siteping/` builds the SitePing feedback service from the owner's fork
(`rashmijain02/SitePing`, pinned commit in `siteping/Dockerfile`: Gitea
provider, `beforeSubmit` review hook, `startAnnotation()`).

- **In the Workspace.** The context header of the three advisor apps shows a
  **Feedback** button (overlay `feedback.tsx`). It loads
  `/feedback/widget.js` and enters SitePing's annotation mode: the user
  draws over (or taps) an element and writes a note. Before anything is
  sent, a dialog shows the exact report and context; "Back" cancels.
- **Element ids.** The overlay marks every widget root with
  `data-feedback-anchor="widget:<widget instance id>"` and
  `data-siteping-ignore="true"` (SitePing then keeps no text from inside
  widgets). The report context holds the widget instance id, the widget
  definition id and name (Workspace store), a stable selector rooted at
  `[data-widget-id=...]` (a `data-testid`, AG Grid `col-id` or a short
  structural path), the element's label (accessible name, heading/button
  text or the column header, amounts redacted), the app, dashboard and tab
  ids, the context-header values, viewport, timestamp and release sha.
- **Privacy.** No screenshots, console or network capture, and no table
  contents. The server stores the page path only and drops any text the
  widget captured. Tokens never reach the browser.
- **Gitea.** Each accepted report opens an issue in
  `$OPENBB_GITEA_FEEDBACK_REPO` on `$OPENBB_GITEA_URL` (both set in the
  host's `generated.env`; compose.yaml only has `example` placeholders) with
  labels `feedback`,
  `app/advisor|trading|portfolio-manager`, `triage` (and `siteping`, which
  the SitePing hooks use to find their issues; missing labels are created).
  The token is the owner's file `secrets/gitea_feedback_token` (mounted only
  into `siteping`; while it is empty, reports are stored without issues).
  The issue number is stored back on the report as a "Gitea sync" comment
  (shown in the inbox) and in `gitea-issues.json`. Resolving or deleting a
  report in the inbox closes its issue.
- **Submit result** (Gitea openbb-feedback#2). The report is saved first;
  the response waits at most 3 s for the Gitea issue and carries
  `giteaIssue: {number, pending, failed}`. A slower issue is filed after the
  response and the widget polls `GET /feedback/issue/<id>` (same-origin) for
  up to 10 s. The widget then shows "Feedback sent: Gitea issue #N", or a
  clear message when the issue failed or is still pending, or "Feedback not
  sent: ..." on an error; a 15 s watchdog replaces any endless spinner.
- **Inbox.** `https://<public host>/feedback/`, unlocked with the key in
  `secrets/siteping_inbox_key` (generated by `init_secrets.py`; read it on
  the Docker host). Only the inbox session may list or triage reports.
  Creating one needs a same-origin request with
  `X-OpenBB-Feedback-Token: <secrets/siteping_reporter_token>`: the seed
  saves that header on the Advisor Demo connection, the overlay reads it
  from there (only a logged-in Workspace session can) and hands it to the
  widget, and the gateway strips it before advisor-demo. Report POSTs are
  limited to 10 per client address and minute
  (`SITEPING_REPORTS_PER_IP_PER_MINUTE`) and 30 accepted reports per hour
  in total (`SITEPING_REPORTS_PER_HOUR`); beyond that the service answers
  429.
- **Storage.** `/mnt/data1/openbb-feedback` (`feedback.json`,
  `gitea-issues.json`), created by `remote.sh`, copied by `backup.sh`.

## SnapTrade connector worker (#1564)

`snaptrade-worker` runs the FS-024 shadow sync (SnapTrade read-only into
`openbb_snaptrade_cache`) once a day. It is **off by default** and stays off
until the owner's G3 approval:

- It is in the compose profile `snaptrade`. `remote.sh up`/deploys never start
  a profile, and `compose.sh build` does not build its image.
- Even when started, it exits 0 unless `SNAPTRADE_WORKER_ENABLED=true` is in
  `secrets.env`. `init_secrets.py` renders every `SNAPTRADE_*` and
  `PDP_SYNC_DB_*` setting into `snaptrade-worker.env`, which only this
  service reads (never `runtime.env`, which the other services share).
- It also does nothing unless the FS-017 control plane has an active binding
  and an approved, unrevoked consent for the owner. Pausing the binding or
  revoking consent (the kill switch) stops the next run before any fetch and
  any run in progress before its next commit.

Isolation:

- **Own image** (`snaptrade-worker.Dockerfile`): only the worker modules and
  hash-locked `cryptography`, `PyMySQL` and `tzdata`; non-root, read-only
  root filesystem, all capabilities dropped, no port, own network
  (`openbb-connector-net`, which no other service joins).
- **Secrets as files only**: `secrets/snaptrade_client_id`,
  `snaptrade_consumer_key`, `snaptrade_sync_db_password` and
  `snaptrade_mirror_keys` are mounted only into this service. The worker
  refuses to start if any secret value is in its environment, or if a proxy
  or CA/TLS override variable (`*_PROXY`, `SSL_CERT_*`, `PYTHONHTTPSVERIFY`,
  `SSLKEYLOGFILE`, ...) is set.
- **Egress**: HTTPS to the pinned official SnapTrade host only, verified TLS
  (system CA store, TLS 1.2+), no proxy, no redirects; enforced in code
  before any request is signed. MySQL is reached with its own
  `PDP_SYNC_DB_*` settings (never `DB_*`); the worker refuses any database
  other than `openbb_portfolio` (control reads) and `openbb_snaptrade_cache`.
  The MySQL session is TLS-encrypted by default (`PDP_SYNC_DB_TLS=required`);
  `verify` also checks the server certificate and host name against the CA
  bundle the owner places in `secrets/snaptrade_sync_db_ca` (created empty).
  Both TLS modes refuse a plaintext fallback. `disabled` is refused unless
  the host is loopback.
- **Single flight**: one run at a time (lock file, per-binding lock and the
  mirror's locking claim).
- **Status**: `/run/snaptrade-worker/health.json` (state, reason code,
  timestamps, operational counts only) and the exit status: 0 ok/disabled,
  1 failed run (`once`), 78 refused settings or secrets. Docker's healthcheck
  runs `python -m portfolio_utils.snaptrade.worker health`; it reports
  unhealthy when the file is stale, the worker refused to start, or the last
  run failed (until a later run does not fail).

Owner steps at G3 (after G0 consent, G1 and the FS-010/FS-011 migrations):

1. Create a MySQL account holding only the `pdp_sync_writer` role
   (`specs/gh-1540-m1-offline-contract/privileges.md`). The control-plane
   gate reads `policy_epochs ... FOR SHARE`; on MySQL 8.0.22+ that needs
   more than SELECT, so confirm the grant with a dry `check`/`once`.
2. In `~/openbb-env/secrets.env` (add the lines if the file predates #1564)
   fill `SNAPTRADE_WORKER_OWNER_ID`, `SNAPTRADE_WORKER_CREDENTIAL_REF` (a
   name you choose for this key pair, e.g. `snaptrade-key-1`; it must equal
   the binding's `secret_ref`), `PDP_SYNC_DB_HOST/PORT/USER`,
   `SNAPTRADE_CLIENT_ID`, `SNAPTRADE_CONSUMER_KEY`, `PDP_SYNC_DB_PASSWORD`
   and `SNAPTRADE_MIRROR_KEYS` (one line:
   `active=k1;k1=<base64 32 bytes>;addressing=<base64 32 bytes>`; generate
   the bytes on the host, never print or copy them, and back the line up
   with the other secrets: losing it makes stored payloads unreadable).
3. Prefer `PDP_SYNC_DB_TLS=verify` with the MySQL server's CA in
   `secrets/snaptrade_sync_db_ca`, and `REQUIRE SSL` on the account.
4. Optional: restrict the host's egress for `openbb-connector-net` to the
   SnapTrade API and the MySQL host with `DOCKER-USER` firewall rules.
5. Create the erasure tombstone ledger once (#1580). The worker refuses every
   run without it (`ledger_unconfigured` / `ledger_missing`). It lives in
   `/mnt/data2/openbb-erasure` (override with `OPENBB_ERASURE_DIR`), outside
   the database and outside `backup.sh`. The directory must exist, owned by
   uid 1000, before the first `docker compose up` ("Layout on the Docker
   host" above; skip the `install` line if you already ran it):

   ```bash
   sudo install -d -o 1000 -g 1000 -m 0700 /mnt/data2/openbb-erasure
   ~/openbb-env/current/deploy/docker/compose.sh run --rm --user 1000:1000 \
       import-wizard python -m portfolio_utils.portfolio_db.erasure_ledger --create
   ```

   Keep a copy of the file somewhere other than the database backups (see
   "Local erasure" below for why).
6. Check offline first, then enable:

   ```bash
   ~/openbb-env/current/deploy/docker/remote.sh up      # renders the secret files
   ~/openbb-env/current/deploy/docker/compose.sh --profile snaptrade run --rm snaptrade-worker check
   # set SNAPTRADE_WORKER_ENABLED=true in secrets.env, then:
   ~/openbb-env/current/deploy/docker/remote.sh up
   ~/openbb-env/current/deploy/docker/compose.sh --profile snaptrade up -d --build snaptrade-worker
   ```

Reconnect after a local disconnect (#1579): the disconnect locks the
binding's `secret_ref`, so the worker refuses the old key files
(`credential_locked`). Rotate the key in SnapTrade, put the new pair in
`SNAPTRADE_CLIENT_ID` / `SNAPTRADE_CONSUMER_KEY`, set a **new**
`SNAPTRADE_WORKER_CREDENTIAL_REF` (e.g. `snaptrade-key-2`), run
`remote.sh up`, approve consent again in the import wizard, then call
`POST /connectors/snaptrade/reconnect` with `{"secret_ref": "snaptrade-key-2"}`.
The same name as before is refused. The binding stays `verifying` until the
continuity check passes; a mismatch goes to owner review.

### Local erasure (#1580)

Erasure is owner-only (session + CSRF, preview then confirm) and stays off
(503) until the owner applies `migrate_erasure`, `migrate_erasure_hardening`
(#1637) and `migrate_mirror_erasure` (each with its phase-2 grants),
switches the wizard to the MySQL control store, and sets `PDP_ERASER_DB_*`
(a user holding only `pdp_eraser`) for the erasure window. The ledger
(`PDP_ERASURE_LEDGER`, above) is written before the database; the worker and
the publishers refuse SnapTrade work while it names a tombstone the database
lacks (after a backup restore, or an erasure that did not finish). The
operator CLI shows and fixes that (dry run unless `--apply`):

```bash
python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid>            # fence status
python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --reapply  # what would run
python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --reapply --apply
python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --anchor   # anchor backfill (dry run)
python -m portfolio_utils.portfolio_db.erasure_ledger --owner <owner-uuid> --anchor --apply
```

`--anchor` is a one-time backfill for an owner erased before #1637 (no anchor
row yet, so no anchor is checked for them). It runs as `pdp_eraser`, verifies
the chain, refuses `ledger_incomplete` when the database holds a tombstone of
the owner that the file does not, and writes the anchor for the current tail
only if the owner has none. An existing anchor is never moved (`anchor:
present, unchanged`). Run it once per such owner after the #1637 deploy.

Order for #1637: phase-1 grants, `migrate_erasure_hardening --apply`, phase-2
grants, then deploy. Do not run an erasure between `--apply` and the deploy;
one that runs fails closed as `incomplete`, and `--reapply --apply` finishes
it after the deploy.

`--reapply --apply` runs the erasure as `pdp_eraser` (`PDP_ERASER_DB_*`) and
re-locks the restored binding through the control plane
(`PDP_PORTFOLIO_DB_*`, a `pdp_owner_control` user). Threat model: the hash
chain detects edits, reordering and lines removed from the middle. Since #1637
every erasure also anchors the ledger's entry count and tail hash in the
database (`erasure_ledger_anchors`), and every fence requires the file to
extend that anchor, so a truncated tail or a rollback to an older copy
(`ledger_truncated`) and a replaced file (`ledger_replaced`) fail closed too.
Not detected: rolling back the database *and* the file to matching older
states together, and a holder of both the `pdp_eraser` credentials and write
access to the ledger (the wizard process) forging lines and moving the anchor
forward; that cannot delete tombstones or roll the database back, so the
restore fence still holds. Keep the directory owner-only and keep a copy outside the
database backups; a lost ledger can only be restored from that copy (a fresh
empty ledger is refused as `ledger_truncated`). Once a binding is erased, that owner cannot connect
SnapTrade again with any binding (owner decision pending).

To stop: pause the binding (kill switch), then
`compose.sh --profile snaptrade stop snaptrade-worker`, and set
`SNAPTRADE_WORKER_ENABLED=false`.

## Deploy (from Git Bash on the owner's PC)

```bash
deploy/docker/deploy.sh            # HEAD
deploy/docker/deploy.sh portfolio  # or any branch, tag or sha
```

It runs `git archive` on the commit (tracked files only) and on the pinned
`third_party/workspace` commit (the local submodule, or the fork's tarball
when it is not checked out), copies both with `scp`, then `remote.sh
install` on the Docker host:

1. extracts to `~/openbb-env/src/<sha>` and archives the tarballs to
   `/mnt/data1/openbb-releases/` (last 10);
2. snapshots the volumes to `/mnt/data1/openbb-backups/pre-deploy-<sha>-*`;
3. creates missing secrets files and renders `secrets/` + `runtime.env`;
4. builds the images (`openbb-*:<sha>`), and only then flips `current` and
   runs `compose up -d`;
5. initializes the Workspace admin and entity; installs the nightly
   backup cron entry;
6. waits up to 10 minutes for health, registers the backends in the
   Workspace (see above), prints the status table and the rollback command.

## Operate

```bash
ssh openbb-host ~/openbb-env/current/deploy/docker/status.sh             # health, images, disk
ssh openbb-host ~/openbb-env/current/deploy/docker/compose.sh ps
ssh openbb-host ~/openbb-env/current/deploy/docker/compose.sh logs -f portfolio-api
ssh openbb-host ~/openbb-env/current/deploy/docker/remote.sh rollback <sha>
```

Health from the PC (with the CA from above):
`curl --cacert openbb-local-ca.crt https://<docker-host>/openbb/widgets.json`,
`.../intel/health`, `https://<docker-host>/`.

## Backups

`backup.sh nightly` runs from the user crontab at 03:17 (entry tagged
`# openbb-backup`) and keeps 7. Each snapshot directory holds one
`tar.gz` per volume plus `stack-generated-secrets.tar.gz` (never
`secrets.env`), `openbb-evidence.tar.gz` (the import wizard's evidence
store, #1488) and `openbb-feedback.tar.gz` (the feedback store, #1490). To restore a volume, stop the stack
(`compose.sh stop`), then:

```bash
docker run --rm -v openbb-data:/v -v /mnt/data1/openbb-backups/<snapshot>:/b:ro \
  python:3.12-slim sh -c 'cd /v && tar -xzf /b/openbb-data.tar.gz'
```

Each run also appends `<UTC time> <ok|failed> <kind>` to
`/mnt/data1/openbb-backups/status/backup-status.log` (no paths or secrets).
advisor-demo mounts that folder read-only and shows the last success in the
Settings & Health **Recovery & Backup** widget (#1515); "unknown" until the
first run. After a successful test restore, record the drill with
`echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) ok restore-drill" >> /mnt/data1/openbb-backups/status/backup-status.log`.
A drill is "overdue" after `ADVISOR_RESTORE_DRILL_DAYS` (default 90).

## Local CI

```bash
deploy/docker/ci.sh HEAD -- --jobs general-linting:code-linting
```

Copies the head tree and its merge-base with `origin/portfolio` to
`/mnt/data1/openbb-ci/trees/`, starts `openbb-ci-runner` (profile `ci`),
and runs `scripts/local_ci.py` in a synthetic two-commit repo
(`origin/portfolio` = base, your branch = head). Jobs needing `pwsh` or
Docker-in-Docker report NOT-REPRODUCIBLE there.

## Owner checklist (the PC at <db-host-ip>)

1. MySQL: add the LAN address to `bind-address` (keep loopback), restart
   MySQL in a maintenance window, and grant `fmp_user` from the Docker host
   only: `CREATE USER 'fmp_user'@'<docker-host-ip>' IDENTIFIED BY '...';`
   `GRANT <same privileges as fmp_user@localhost> ON openbb_fmp_cache_test.* TO 'fmp_user'@'<docker-host-ip>';`
2. Firewall: inbound TCP 3306 allowed from <docker-host-ip> only (MySQL
   stays on the LAN).
3. LiteLLM: stays on loopback. Run
   `pwsh -File deploy/docker/windows/install-llm-tunnel.ps1` (see "LLM
   access"). Cleanup: you may remove the Windows firewall rule "OpenBB
   <docker-host> - LiteLLM 4000"; it is no longer needed.
4. On the Docker host, create the erasure ledger directory
   (`sudo install -d -o 1000 -g 1000 -m 0700 /mnt/data2/openbb-erasure`), fill in `~/openbb-env/secrets.env`, then `remote.sh up`.
5. Before the first write-enabled start, back up `openbb_fmp_cache_test`.

## Notes and known gaps

- Package set: the full local closure found in #1311 (core, platform_api,
  backtest, fmp, fmp_cached, techtrade, portfolio, portfolio_intel,
  mcp_server, equity, etf, index, news, regulators, technical,
  portfolio_utils), installed non-editable.
- Assets: non-editable `openbb_portfolio` resolves `assets/` under
  site-packages (#1311 defect 4, fix not merged). The image symlinks
  `site-packages/assets` to the release's `extensions/portfolio/assets`.
- Data root: `HOME=/data` (volume `openbb-data`), so `jobs.db` and
  `user_settings.json` persist outside the image.
- The MCP server runs the default `platform-standard` profile. Portfolio
  profiles over HTTP require `OPENBB_MCP_SERVER_AUTH` (add it to
  `secrets.env` if needed).
- The Workspace frontend is the upstream `build:runtime` bundle served by
  nginx; `WORKSPACE_BACKEND_URL` is written to `config.js` at start.

### Not deployed

- **SitePing (1425).** The OpenBB integration exists only as uncommitted
  files in a local SitePing checkout; it hard-codes loopback origins,
  keeps its access key under Windows `%LOCALAPPDATA%`, and is documented
  as "not a multi-user or remotely exposed deployment". Exposing it on the
  LAN needs an owner decision on origins and access control, and its
  source needs to be pushed first.

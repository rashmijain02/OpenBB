#!/usr/bin/env python3
"""Generate the stack's internal secrets on the Docker host (never printed).

Run by remote.sh on every deploy; it only creates files that are missing,
so existing secrets (and therefore Workspace logins, stored data
encrypted with the AES key, and widget tokens) survive redeploys.

Creates, all mode 600 under OPENBB_ENV_DIR:

* ``secrets.env``: owner TEMPLATE with placeholder values only (FMP key,
  MySQL ``fmp_user`` password, LiteLLM URL and key). The owner fills it in.
* ``generated.env``: ``PI_WIDGET_BACKEND_TOKEN`` (as the Windows installer
  does when absent).
* ``secrets/portfolio_api_token``: the Portfolio API bearer token (#1486),
  generated the same way when missing or empty. compose mounts it only into
  portfolio-api; seed_workspace.py puts it in the Portfolio connection's
  headers. It is not derived from ``secrets.env``.
* ``secrets/import_wizard_token``: the import wizard's bearer token (#1488),
  generated the same way; mounted only into import-wizard and added by
  seed_workspace.py to the Document Import connection's headers.
* ``secrets/import_wizard_owner_secret``: the import wizard's owner secret
  (#1558) for its owner session (connector controls), generated the same way
  and always distinct from ``import_wizard_token`` (a copy of the widget token
  is replaced). Mounted only into import-wizard; the owner reads it on the
  Docker host to log in. Never added to any Workspace connection.
* ``secrets/pi_widget_backend_token``: ``PI_WIDGET_BACKEND_TOKEN`` from
  ``generated.env`` (#1535), re-synced on every run (empty when it has
  none, so compose can start); mounted only into advisor-demo,
  portfolio-intel-ux and mcp-server (#1484). No container loads
  ``generated.env`` itself.
* ``secrets/advisor_demo_token``: the advisor demo's bearer token (PR #1491
  F1), generated the same way; mounted only into advisor-demo and added by
  seed_workspace.py to the Advisor Demo connection and custom agent headers.
* ``secrets/siteping_reporter_token``: the feedback reporter token (PR #1491
  F2), generated the same way; mounted only into siteping and saved by
  seed_workspace.py on the Advisor Demo connection, where the Workspace
  overlay (logged-in sessions only) reads it.
* ``secrets/siteping_inbox_key``: the feedback triage inbox key (#1490),
  generated the same way; mounted only into siteping. ``secrets/
  gitea_feedback_token`` is the owner's Gitea token: created EMPTY when
  missing (so compose can start) and never written otherwise.
* ``workspace/backend.env``: Workspace backend settings with the same
  overrides as scripts/setup_self_hosted_workspace.ps1 (#1261), adapted to
  the HTTPS gateway origin, with freshly generated JWT/AES/storage secrets.
  Its browser-facing URL keys are re-synced on every run (#1486 F1).
* ``workspace/admin-config.toml`` and ``workspace/admin-credentials.json``:
  the local Workspace admin login (read it on the Docker host; never copy it).

* ``secrets/snaptrade_client_id``, ``snaptrade_consumer_key``,
  ``snaptrade_sync_db_password`` and ``snaptrade_mirror_keys`` (#1564):
  derived from ``secrets.env`` like the other secrets below (EMPTY until the
  owner fills them at G3); mounted only into the snaptrade-worker service.
  ``secrets/snaptrade_sync_db_ca`` (owner's MySQL CA for
  ``PDP_SYNC_DB_TLS=verify``) is created EMPTY and never overwritten.
  ``SNAPTRADE_*`` and ``PDP_SYNC_DB_*`` settings go to
  ``snaptrade-worker.env`` (read only by that service), not ``runtime.env``.

* ``runtime.env`` and ``secrets/<name>``: derived from ``secrets.env`` on
  EVERY run (the owner edits only ``secrets.env``). Secret values go to
  mode-600 files that compose mounts at ``/run/secrets/<name>``; everything
  else goes to ``runtime.env``. Containers therefore never carry the secret
  values in their environment (``docker inspect``).

The Workspace template (``backend/envs/.env.sqlite.example``) is read from
the release tree; the submodule itself is not modified.
"""

# Operator CLI: prints are its output, docker is resolved from PATH.
# ruff: noqa: T201, S603, S607

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
from pathlib import Path

SECRETS_TEMPLATE = """\
# OpenBB the Docker host stack secrets: TEMPLATE (placeholders only).
# The owner fills in every CHANGE_ME value on the Docker host. Keep mode 600.
# Never commit, print or copy this file. After editing, run:
#   ~/openbb-env/current/deploy/docker/remote.sh up

# FMP data provider key (read as fmp_api_key / fmp_cached_api_key credentials)
FMP_API_KEY=CHANGE_ME
FMP_CACHED_API_KEY=CHANGE_ME

# MySQL fmp_cached database on the owner's PC (LAN, firewall scoped to the Docker host)
DB_HOST=CHANGE_ME_DB_HOST
DB_PORT=3306
DB_USER=fmp_user
DB_PASSWORD=CHANGE_ME
DB_NAME=openbb_fmp_cache_test

# Import wizard owner id (#1558): the single owner's UUID in openbb_portfolio.
# Empty keeps the connector controls closed (owner login answers 503).
IMPORT_WIZARD_OWNER_ID=

# LiteLLM proxy on the owner's PC (loopback-only there). It is reached through
# a reverse ssh tunnel + the openbb-llm-relay container; the base URLs are set
# by compose.yaml (LITELLM_BASE_URL / COPILOT_PROXY_BASE_URL), not here.
LITELLM_API_KEY=CHANGE_ME
# portfolio-api custom copilot reads this name; keep it equal to the above
COPILOT_PROXY_API_KEY=CHANGE_ME

# SnapTrade connector worker (#1564). Disabled until the owner enables it at
# G3: set SNAPTRADE_WORKER_ENABLED=true AND start the `snaptrade` compose
# profile (remote.sh never starts it). Leave everything blank until then.
SNAPTRADE_WORKER_ENABLED=false
# openbb_portfolio owner UUID whose consent/binding the worker syncs
SNAPTRADE_WORKER_OWNER_ID=
# Name of the mounted SnapTrade key pair (owner-chosen, e.g. snaptrade-key-1;
# never derived from the key). Must equal the binding's secret_ref; change it
# when you rotate the key files on a reconnect (#1579).
SNAPTRADE_WORKER_CREDENTIAL_REF=
# MySQL account holding ONLY the pdp_sync_writer role (privileges.md)
PDP_SYNC_DB_HOST=
PDP_SYNC_DB_PORT=3306
PDP_SYNC_DB_USER=
# required (encrypted), verify (also checks the server certificate against
# secrets/snaptrade_sync_db_ca, a PEM CA you place there), or disabled
PDP_SYNC_DB_TLS=required
# The settings above go to snaptrade-worker.env (read ONLY by that service),
# never to runtime.env. Secrets: written to secrets/snaptrade_* files and
# mounted ONLY into snaptrade-worker.
SNAPTRADE_CLIENT_ID=
SNAPTRADE_CONSUMER_KEY=
PDP_SYNC_DB_PASSWORD=
# Mirror payload keys, one line: active=k1;k1=<base64 32 bytes>;addressing=<base64 32 bytes>
SNAPTRADE_MIRROR_KEYS=
"""


# secrets.env key -> file name under ~/openbb-env/secrets/ (and compose secret)
SECRET_FILES = {
    "DB_PASSWORD": "db_password",
    "FMP_API_KEY": "fmp_api_key",
    "FMP_CACHED_API_KEY": "fmp_cached_api_key",
    "LITELLM_API_KEY": "litellm_api_key",
    "COPILOT_PROXY_API_KEY": "copilot_proxy_api_key",
    # #1564: SnapTrade connector worker only (blank until the owner's G3).
    "SNAPTRADE_CLIENT_ID": "snaptrade_client_id",
    "SNAPTRADE_CONSUMER_KEY": "snaptrade_consumer_key",
    "PDP_SYNC_DB_PASSWORD": "snaptrade_sync_db_password",
    "SNAPTRADE_MIRROR_KEYS": "snaptrade_mirror_keys",
}

#: Secret files mounted only into the snaptrade-worker service (#1564).
SNAPTRADE_WORKER_SECRETS = (
    "snaptrade_client_id",
    "snaptrade_consumer_key",
    "snaptrade_sync_db_password",
    "snaptrade_mirror_keys",
    "snaptrade_sync_db_ca",
)
#: Owner-placed MySQL CA bundle for PDP_SYNC_DB_TLS=verify: created EMPTY.
SNAPTRADE_DB_CA_FILE = "snaptrade_sync_db_ca"
#: Non-secret worker settings: rendered to snaptrade-worker.env (read only by
#: that service), never to runtime.env, which every other service loads.
SNAPTRADE_WORKER_ENV_FILE = "snaptrade-worker.env"
SNAPTRADE_WORKER_ENV_PREFIXES = ("SNAPTRADE_", "PDP_SYNC_DB_")


# Generated (not derived from secrets.env), so render_runtime never rewrites it.
PORTFOLIO_API_TOKEN_FILE = "portfolio_api_token"  # noqa: S105  # nosec B105
IMPORT_WIZARD_TOKEN_FILE = "import_wizard_token"  # noqa: S105  # nosec B105
# #1558: owner session secret, distinct from the widget token above.
IMPORT_WIZARD_OWNER_SECRET_FILE = (
    "import_wizard_owner_secret"  # noqa: S105  # nosec B105
)
# #1535: a copy of generated.env's PI_WIDGET_BACKEND_TOKEN, for advisor-demo.
PI_WIDGET_TOKEN_FILE = "pi_widget_backend_token"  # noqa: S105  # nosec B105
# Feedback service (#1490): generated inbox key; the Gitea token is the owner's.
SITEPING_INBOX_KEY_FILE = "siteping_inbox_key"
# PR #1491: advisor-demo bearer token and the feedback reporter token.
ADVISOR_DEMO_TOKEN_FILE = "advisor_demo_token"  # noqa: S105  # nosec B105
SITEPING_REPORTER_TOKEN_FILE = "siteping_reporter_token"  # noqa: S105  # nosec B105
GITEA_FEEDBACK_TOKEN_FILE = "gitea_feedback_token"  # noqa: S105  # nosec B105

# Owned by compose.yaml (tunnel relay on the network gateway); a stale value in
# secrets.env must not reach runtime.env.
COMPOSE_OWNED = frozenset({"LITELLM_BASE_URL", "COPILOT_PROXY_BASE_URL"})


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines like compose's env_file (comments, quotes)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _replace_private(path: Path, text: str) -> None:
    """Atomically (re)write ``path`` with mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    tmp.chmod(0o600)
    os.replace(tmp, path)


def render_runtime(env_dir: Path) -> None:
    """Split secrets.env into ``secrets/*`` files and ``runtime.env``."""
    values = parse_env((env_dir / "secrets.env").read_text(encoding="utf-8"))
    secrets_dir = env_dir / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    secrets_dir.chmod(0o700)
    for key, name in SECRET_FILES.items():
        # No trailing newline: the value is read verbatim.
        _replace_private(secrets_dir / name, values.get(key, ""))
    plain = {
        key: value
        for key, value in values.items()
        if key not in SECRET_FILES and key not in COMPOSE_OWNED
    }
    worker = {
        k: v for k, v in plain.items() if k.startswith(SNAPTRADE_WORKER_ENV_PREFIXES)
    }
    runtime = "".join(f"{k}={v}\n" for k, v in plain.items() if k not in worker)
    _replace_private(env_dir / "runtime.env", runtime)
    # #1564: the connector worker's settings stay out of every other service.
    _replace_private(
        env_dir / SNAPTRADE_WORKER_ENV_FILE,
        "".join(f"{k}={v}\n" for k, v in worker.items()),
    )


def _token(nbytes: int) -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(nbytes)).rstrip(b"=").decode()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _service_token(signing_secret: str) -> str:
    header = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64url(b'{"sub":"pro"}')
    unsigned = f"{header}.{payload}"
    signature = hmac.new(signing_secret.encode(), unsigned.encode(), hashlib.sha256)
    return f"{unsigned}.{_b64url(signature.digest())}"


def _write_private(path: Path, text: str) -> bool:
    """Create ``path`` with mode 600; return False when it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return True


def ensure_portfolio_api_token(env_dir: Path) -> bool:
    """Create ``secrets/portfolio_api_token`` when missing or empty (#1486)."""
    return ensure_token_file(env_dir, PORTFOLIO_API_TOKEN_FILE)


def ensure_token_file(env_dir: Path, name: str) -> bool:
    """Create ``secrets/<name>`` with a fresh token when missing or empty."""
    path = env_dir / "secrets" / name
    if path.is_file() and path.read_text(encoding="utf-8").strip():
        path.chmod(0o600)
        return False
    # No trailing newline: the value is read verbatim.
    _replace_private(path, _token(32))
    return True


def ensure_owner_secret(env_dir: Path) -> bool:
    """Create ``secrets/import_wizard_owner_secret`` (#1558); keep it distinct.

    Like :func:`ensure_token_file`, but a value equal to the widget token (or
    shorter than the import wizard's 32-character minimum) is replaced, so the
    owner secret never grants only what the widget token already does.
    """
    path = env_dir / "secrets" / IMPORT_WIZARD_OWNER_SECRET_FILE
    widget_path = env_dir / "secrets" / IMPORT_WIZARD_TOKEN_FILE
    widget = (
        widget_path.read_text(encoding="utf-8").strip() if widget_path.is_file() else ""
    )
    if path.is_file():
        current = path.read_text(encoding="utf-8").strip()
        if len(current) >= 32 and not hmac.compare_digest(
            current.encode(), widget.encode()
        ):
            path.chmod(0o600)
            return False
    value = _token(32)
    while widget and hmac.compare_digest(value.encode(), widget.encode()):
        value = _token(32)  # pragma: no cover - 256-bit collision
    # No trailing newline: the value is read verbatim.
    _replace_private(path, value)
    return True


def sync_pi_widget_token(env_dir: Path) -> bool:
    """Write ``secrets/pi_widget_backend_token`` from ``generated.env`` (#1535).

    Returns True when the file was created or changed. The value is never
    printed or logged.
    """
    gen = env_dir / "generated.env"
    value = ""
    if gen.is_file():
        value = parse_env(gen.read_text(encoding="utf-8")).get(
            "PI_WIDGET_BACKEND_TOKEN", ""
        )
    path = env_dir / "secrets" / PI_WIDGET_TOKEN_FILE
    if path.is_file() and path.read_text(encoding="utf-8") == value:
        path.chmod(0o600)
        return False
    # No trailing newline: the value is read verbatim.
    _replace_private(path, value)
    return True


PLACEHOLDER_HOST = "docker-host.example"


def ensure_owner_file(env_dir: Path, name: str) -> bool:
    """Create an EMPTY ``secrets/<name>`` (mode 600) when missing; never touch content.

    Compose needs the file to exist to start the service; the owner writes
    the value (the feedback service runs without Gitea while it is empty).
    """
    path = env_dir / "secrets" / name
    if path.is_file():
        path.chmod(0o600)
        return False
    _replace_private(path, "")
    return True


def public_address(env_dir: Path, key: str, default: str = "") -> str:
    """``key`` from the process env, else from ``generated.env`` (as compose.sh)."""
    value = os.environ.get(key, "")
    if not value:
        path = env_dir / "generated.env"
        if path.is_file():
            value = parse_env(path.read_text(encoding="utf-8")).get(key, "")
    return value or default


def backend_urls(
    public_host: str, frontend_port: str, public_ip: str = ""
) -> dict[str, str]:
    """Browser-facing Workspace URLs: the HTTPS gateway origin (#1486 F1).

    The plain-HTTP frontend origins stay in the CORS list for the
    ``OPENBB_EXPOSE_HTTP=1`` escape hatch.
    """
    frontend = f"https://{public_host}"
    origins = ",".join(
        dict.fromkeys(
            [
                frontend,
                f"http://{public_host}:{frontend_port}",
                *(
                    f"http://{host}:{frontend_port}"
                    for host in (public_ip or os.environ.get("OPENBB_PUBLIC_IP"),)
                    if host
                ),
            ]
        )
    )
    return {
        "FRONTENDURL": frontend,
        "SELFURL": f"{frontend}/api/workspace",
        "PROURL": frontend,
        "BACKEND_CORS_ORIGINS": origins,
    }


def sync_backend_urls(path: Path, urls: dict[str, str]) -> bool:
    """Rewrite only the URL keys of an existing ``backend.env``.

    ``backend.env`` is created once (it holds the JWT/AES secrets), so a
    change of the browser-facing origin must be applied in place. Every other
    line is kept verbatim. Returns True when the file changed.
    """
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    seen: set[str] = set()
    lines = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in urls and not line.lstrip().startswith("#"):
            lines.append(f"{key}={urls[key]}")
            seen.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in urls.items() if key not in seen)
    new = "\n".join(lines) + "\n"
    if new == text:
        return False
    _replace_private(path, new)
    return True


def _backend_env(
    template: Path, public_host: str, frontend_port: str, public_ip: str = ""
) -> str:
    values: dict[str, str] = {}
    for line in template.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, value = stripped.split("=", 1)
            values[key.strip()] = value
    jwt_secret = _token(64)
    urls = backend_urls(public_host, frontend_port, public_ip)
    values.update(
        {
            "DATABASE_TYPE": "sqlite",
            "DB_PATH": "/opt/code/local_storage/workspace.db",
            "REDIS_HOST": "workspace-redis",
            "REDIS_PASS": "",
            "MODE": "onprem",
            "JWT_SECRET": jwt_secret,
            "OPENBB_AUTH_TOKEN": _service_token(jwt_secret),
            "OPENBB_AES_KEY": _token(32),
            "FRONTENDURL": urls["FRONTENDURL"],
            "SELFURL": urls["SELFURL"],
            "PROURL": urls["PROURL"],
            "OPENBB_FRONTEND_USER_AGENT": "workspace-docker-host",
            "OPENBB_AI_USER_AGENT": "workspace-docker-host",
            "STORAGE_PROVIDER": "folder",
            "FOLDER_STORAGE_PATH": "/opt/code/local_storage",
            "LOCAL_STORAGE_SECRET_KEY": _token(48),
            "DISABLE_REGISTRATION": "1",
            "DISABLE_CORS": "0",
            "BACKEND_CORS_ORIGINS": urls["BACKEND_CORS_ORIGINS"],
            "HUBSPOT": "0",
            "PROMETHEUS": "0",
            "WORKERS": "1",
        }
    )
    return "".join(f"{key}={value}\n" for key, value in values.items())


def main() -> int:
    """Run the command-line entry point."""
    env_dir = Path(os.environ["OPENBB_ENV_DIR"])
    release = Path(os.environ["OPENBB_RELEASE_DIR"])
    # remote.sh runs this without compose.sh's environment, so fall back to
    # generated.env like compose.sh does (#1486 F1).
    public_host = public_address(env_dir, "OPENBB_PUBLIC_HOST", PLACEHOLDER_HOST)
    public_ip = public_address(env_dir, "OPENBB_PUBLIC_IP")
    frontend_port = os.environ.get("WORKSPACE_PORT", "1420")
    created: list[str] = []

    if _write_private(env_dir / "secrets.env", SECRETS_TEMPLATE):
        created.append("secrets.env (template)")
    if _write_private(
        env_dir / "generated.env", f"PI_WIDGET_BACKEND_TOKEN={_token(32)}\n"
    ):
        created.append("generated.env")

    if ensure_portfolio_api_token(env_dir):
        created.append("secrets/portfolio_api_token")
    if ensure_token_file(env_dir, IMPORT_WIZARD_TOKEN_FILE):
        created.append("secrets/import_wizard_token")
    if ensure_owner_secret(env_dir):
        created.append(f"secrets/{IMPORT_WIZARD_OWNER_SECRET_FILE}")
    if sync_pi_widget_token(env_dir):
        created.append(f"secrets/{PI_WIDGET_TOKEN_FILE} (synced)")
    if ensure_token_file(env_dir, SITEPING_INBOX_KEY_FILE):
        created.append("secrets/siteping_inbox_key")
    for name in (ADVISOR_DEMO_TOKEN_FILE, SITEPING_REPORTER_TOKEN_FILE):
        if ensure_token_file(env_dir, name):
            created.append(f"secrets/{name}")
    if ensure_owner_file(env_dir, SNAPTRADE_DB_CA_FILE):
        created.append(f"secrets/{SNAPTRADE_DB_CA_FILE} (EMPTY: owner CA for verify)")
    if ensure_owner_file(env_dir, GITEA_FEEDBACK_TOKEN_FILE):
        created.append("secrets/gitea_feedback_token (EMPTY: owner must fill it)")

    template = (
        release / "third_party/workspace/backend-api/backend/envs/.env.sqlite.example"
    )
    if not template.is_file():
        print("Workspace env template missing from the release tree", file=sys.stderr)
        return 1
    ws_dir = env_dir / "workspace"
    if _write_private(
        ws_dir / "backend.env",
        _backend_env(template, public_host, frontend_port, public_ip),
    ):
        created.append("workspace/backend.env")
    elif public_host != PLACEHOLDER_HOST and sync_backend_urls(
        ws_dir / "backend.env", backend_urls(public_host, frontend_port, public_ip)
    ):
        created.append("workspace/backend.env URLs (updated)")

    config = ws_dir / "admin-config.toml"
    if not config.exists():
        email = "workspace-admin@example.com"
        password = f"{_token(24)}A1!"
        _write_private(
            config,
            "[entity]\n"
            'name = "openbb-docker"\nseats = 10\naum = 0\n'
            'company_type = "CORPORATION"\norganization_size = "SMALL"\ncountry = "DOM"\n\n'
            "[[admins]]\n"
            f'email = "{email}"\nfirst_name = "Local"\nlast_name = "Admin"\n'
            f'password = "{password}"\n',
        )
        _write_private(
            ws_dir / "admin-credentials.json",
            json.dumps({"Email": email, "Password": password}, indent=2) + "\n",
        )
        created.append("workspace/admin-config.toml")

    render_runtime(env_dir)

    for path in [env_dir / "secrets.env", env_dir / "generated.env", *ws_dir.glob("*")]:
        if path.is_file():
            path.chmod(0o600)
    print(
        "secrets: created "
        + (", ".join(created) if created else "nothing (all present)")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

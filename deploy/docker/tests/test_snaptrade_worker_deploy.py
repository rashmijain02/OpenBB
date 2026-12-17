"""SnapTrade connector worker deployment checks (#1564; no Docker needed).

python -m pytest deploy/docker/tests -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import importlib.util
import os
import re
import stat
import sys
from pathlib import Path

import pytest
import yaml

DOCKER_DIR = Path(__file__).resolve().parent.parent
WORKER_SECRETS = {
    "snaptrade_client_id",
    "snaptrade_consumer_key",
    "snaptrade_sync_db_password",
    "snaptrade_mirror_keys",
    "snaptrade_sync_db_ca",
}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, DOCKER_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


init_secrets = _load("init_secrets")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((DOCKER_DIR / "compose.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def worker(compose) -> dict:
    return compose["services"]["snaptrade-worker"]


# --- init_secrets --------------------------------------------------------------
def test_template_ships_the_worker_disabled_with_blank_placeholders():
    values = init_secrets.parse_env(init_secrets.SECRETS_TEMPLATE)
    assert values["SNAPTRADE_WORKER_ENABLED"] == "false"
    for key in (
        "SNAPTRADE_WORKER_OWNER_ID",
        "PDP_SYNC_DB_HOST",
        "PDP_SYNC_DB_USER",
        "SNAPTRADE_CLIENT_ID",
        "SNAPTRADE_CONSUMER_KEY",
        "PDP_SYNC_DB_PASSWORD",
        "SNAPTRADE_MIRROR_KEYS",
    ):
        assert values[key] == "", key


def test_worker_secrets_are_secret_files_never_runtime_env(tmp_path):
    assert set(init_secrets.SNAPTRADE_WORKER_SECRETS) == WORKER_SECRETS
    mapped = {
        init_secrets.SECRET_FILES[k]
        for k in (
            "SNAPTRADE_CLIENT_ID",
            "SNAPTRADE_CONSUMER_KEY",
            "PDP_SYNC_DB_PASSWORD",
            "SNAPTRADE_MIRROR_KEYS",
        )
    }
    assert mapped == WORKER_SECRETS - {"snaptrade_sync_db_ca"}
    (tmp_path / "secrets.env").write_text(
        "SNAPTRADE_WORKER_ENABLED=true\n"
        "SNAPTRADE_WORKER_OWNER_ID=0b5f0c1e-1111-4111-8111-111111111111\n"
        "PDP_SYNC_DB_HOST=db.example\n"
        "DB_HOST=shared.example\n"
        "SNAPTRADE_CONSUMER_KEY=CANARY-CONSUMER-KEY-0000\n"
        "PDP_SYNC_DB_PASSWORD=CANARY-DB-PASSWORD-0000\n",
        encoding="utf-8",
    )
    init_secrets.render_runtime(tmp_path)
    runtime = (tmp_path / "runtime.env").read_text(encoding="utf-8")
    worker_env = (tmp_path / "snaptrade-worker.env").read_text(encoding="utf-8")
    assert "CANARY" not in runtime + worker_env
    # Worker settings reach only the worker's own env file (#1564 review).
    for key in ("SNAPTRADE_", "PDP_SYNC_DB_", "0b5f0c1e", "db.example"):
        assert key not in runtime, key
    assert "SNAPTRADE_WORKER_ENABLED=true" in worker_env
    assert "PDP_SYNC_DB_HOST=db.example" in worker_env
    assert "DB_HOST=shared.example" in runtime and "shared" not in worker_env
    secrets = tmp_path / "secrets"
    assert (secrets / "snaptrade_consumer_key").read_text() == (
        "CANARY-CONSUMER-KEY-0000"
    )
    # Keys absent from secrets.env still get an EMPTY file (compose can start;
    # the worker refuses an empty secret).
    assert (secrets / "snaptrade_client_id").read_text() == ""
    assert (secrets / "snaptrade_mirror_keys").read_text() == ""
    assert init_secrets.ensure_owner_file(tmp_path, "snaptrade_sync_db_ca") is True
    assert (secrets / "snaptrade_sync_db_ca").read_text() == ""
    if os.name == "posix":
        for name in WORKER_SECRETS:
            assert stat.S_IMODE((secrets / name).stat().st_mode) == 0o600


# --- compose ---------------------------------------------------------------------
def test_worker_is_behind_a_profile_and_never_started_by_default(worker):
    assert worker["profiles"] == ["snaptrade"]
    remote = (DOCKER_DIR / "remote.sh").read_text(encoding="utf-8")
    assert "snaptrade" not in remote


def test_worker_exposes_no_port_and_is_hardened(worker):
    for key in ("ports", "expose", "network_mode", "privileged", "cap_add"):
        assert key not in worker, key
    assert worker["read_only"] is True
    assert worker["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in worker["security_opt"]
    assert worker["user"] == "1000:1000"
    assert worker["restart"] == "on-failure:3"
    assert worker["healthcheck"]["test"] == [
        "CMD",
        "python",
        "-m",
        "portfolio_utils.snaptrade.worker",
        "health",
    ]


def test_erasure_ledger_is_configured_read_only_for_the_worker(compose, worker):
    """#1580: the worker needs the ledger (fail closed) and cannot write it."""
    path = worker["environment"]["PDP_ERASURE_LEDGER"]
    assert path.startswith("/erasure/")
    assert worker["volumes"] == [
        "${OPENBB_ERASURE_DIR:-/mnt/data2/openbb-erasure}:/erasure:ro"
    ]
    wizard = compose["services"]["import-wizard"]
    assert wizard["environment"]["PDP_ERASURE_LEDGER"] == path
    assert "${OPENBB_ERASURE_DIR:-/mnt/data2/openbb-erasure}:/erasure" in (
        wizard["volumes"]
    )
    for name, svc in compose["services"].items():
        if name not in {"snaptrade-worker", "import-wizard"}:
            assert not any("erasure" in str(v) for v in svc.get("volumes", [])), name
    backup = (DOCKER_DIR / "backup.sh").read_text(encoding="utf-8")
    assert "openbb-erasure" not in backup  # never restored with the database


def test_readme_creates_the_ledger_dir_as_uid_1000_before_compose_up():
    """#1637: Docker creates a missing bind-mount source as root, and the wizard
    (uid 1000) could not write the ledger. The README must create it first.
    """
    text = (DOCKER_DIR / "README.md").read_text(encoding="utf-8")
    install = "sudo install -d -o 1000 -g 1000 -m 0700 /mnt/data2/openbb-erasure"
    layout = text.split("## Layout on the Docker host", 1)[1].split("\n## ", 1)[0]
    assert install in layout
    assert "before the first `docker compose up`" in layout
    checklist = text.split("## Owner checklist", 1)[1].split("\n## ", 1)[0]
    assert install in checklist
    assert checklist.index(install) < checklist.index("remote.sh up")


def test_worker_gets_only_its_own_secrets_as_files(compose, worker):
    assert set(worker["secrets"]) == WORKER_SECRETS
    for name in WORKER_SECRETS:
        assert compose["secrets"][name]["file"].endswith(f"/secrets/{name}")
    env = worker["environment"]
    assert env["SNAPTRADE_WORKER_SECRETS_DIR"] == "/run/secrets"
    assert not any(
        re.search(r"KEY|SECRET|PASSWORD|TOKEN|CLIENT_ID", k) and not k.endswith("_DIR")
        for k in env
    )
    assert "SNAPTRADE_WORKER_ENABLED" not in env  # owner-controlled, runtime.env
    assert worker["env_file"] == [
        "${OPENBB_ENV_DIR:?set by compose.sh}/snaptrade-worker.env"
    ]


def test_no_other_service_holds_the_worker_secrets(compose):
    for name, service in compose["services"].items():
        if name == "snaptrade-worker":
            continue
        mounted = {
            s if isinstance(s, str) else s["source"] for s in service.get("secrets", [])
        }
        assert not mounted & WORKER_SECRETS, name
        text = yaml.safe_dump(service)
        assert "snaptrade" not in text.lower(), name


def test_worker_has_no_proxy_and_its_own_network(compose, worker):
    env = worker["environment"]
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        assert env[name] == ""
    assert worker["networks"] == ["openbb-connector-net"]
    for name, service in compose["services"].items():
        if name != "snaptrade-worker":
            assert "openbb-connector-net" not in (service.get("networks") or []), name
    assert compose["networks"]["openbb-connector-net"]["name"] == "openbb-connector-net"


# --- image -------------------------------------------------------------------------
def test_worker_image_is_minimal_non_root_and_hash_locked(worker):
    assert worker["build"]["dockerfile"] == "deploy/docker/snaptrade-worker.Dockerfile"
    dockerfile = (DOCKER_DIR / "snaptrade-worker.Dockerfile").read_text("utf-8")
    assert "EXPOSE" not in dockerfile
    assert "USER 1000:1000" in dockerfile
    assert '"portfolio_utils.snaptrade.worker"' in dockerfile
    assert "--require-hashes" in dockerfile
    assert not re.search(
        r"^\s*(ENV|ARG)\s.*(KEY|SECRET|PASSWORD|TOKEN)", dockerfile, re.M
    )
    reqs = (DOCKER_DIR / "snaptrade-worker-requirements.txt").read_text("utf-8")
    pins = re.findall(
        r"^([A-Za-z0-9_.-]+)==\S+ \\\n\s+--hash=sha256:[0-9a-f]{64}$", reqs, re.M
    )
    names = [line.split("==")[0] for line in reqs.splitlines() if "==" in line]
    assert names and pins == names
    assert not any(n.lower().startswith("snaptrade") for n in names)
    ignore = (DOCKER_DIR / "snaptrade-worker.Dockerfile.dockerignore").read_text(
        "utf-8"
    )
    lines = [ln for ln in ignore.splitlines() if ln and not ln.startswith("#")]
    assert lines[0] == "*"

"""Isolated SnapTrade connector worker service (FS-023, #1564).

The entry point of the ``snaptrade-worker`` container
(``deploy/docker/snaptrade-worker.Dockerfile``). It runs the FS-024 shadow
sync on a daily schedule and is the only process that holds the SnapTrade
Personal API key and the source-mirror writer (``pdp_sync_writer``)
credentials.

Rules
-----
* **Disabled by default.** Nothing happens unless ``SNAPTRADE_WORKER_ENABLED``
  is ``true``; a disabled worker exits 0 before reading any secret. The
  compose service is also behind the ``snaptrade`` profile (owner G3).
* **Secrets are files only.** The API key pair, the DB password and the
  mirror payload keys are read from fixed file names under
  ``SNAPTRADE_WORKER_SECRETS_DIR`` (``/run/secrets``). A secret value in the
  environment is refused at startup, and the CLI has no secret arguments.
  Files must be regular (not symlinks), single-line, at most 4 KiB and, on
  POSIX, not world-accessible.
* **Verified TLS, official host only.** Reads go through
  :class:`~portfolio_utils.snaptrade.transport.UrllibTransport` (verifying
  context, no proxy handler, no redirects, host pinned by the operation
  allowlist). Proxy, CA-bundle, ``PYTHONHTTPSVERIFY``, ``OPENSSL_CONF`` and
  ``SSLKEYLOGFILE`` overrides in the environment are refused at startup.
* **Own DB settings.** ``PDP_SYNC_DB_HOST/PORT/USER/TLS`` only (never ``DB_*``,
  ``MYSQL_*`` or ``user_settings``); the connector refuses every database
  other than ``openbb_portfolio`` (control reads) and
  ``openbb_snaptrade_cache`` (mirror writes).
* **Kill switch.** Each scheduled run asks the FS-017 gate first
  (:meth:`ConnectorControl.request_sync`); a paused/disconnected binding or
  a missing/revoked/expired consent records ``blocked`` and fetches nothing.
  The shadow sync re-checks the gate and policy epoch before every resource
  and before every COMMIT.
* **Credential reference (FS-038 #1579).** ``SNAPTRADE_WORKER_CREDENTIAL_REF``
  names the mounted key pair (a stable, owner-chosen name, never derived from
  the key). A run fetches nothing unless the binding's ``secret_ref`` equals
  it: a local disconnect locks the reference (``locked:...``) and a reconnect
  needs a new name, so the old key files are unusable until the owner rotates
  them and sets the new name here.
* **Erasure fence (FS-039 #1580).** ``PDP_ERASURE_LEDGER`` (absolute path,
  required when enabled) names the tombstone ledger. A run fetches nothing
  while a ledger tombstone is missing from the database (a backup was
  restored: ``restore_fence_closed``), when the binding was erased
  (``connector_erased``) or when the configured credential name was erased
  (``credential_erased``), even if a restored binding row says ``ready``.
* **Single flight.** A process lock file in the state dir, plus the shadow
  sync's per-binding lock and the mirror's locking claim.
* **No port.** Status is the health file (``<state dir>/health.json``) and
  the exit status; ``python -m portfolio_utils.snaptrade.worker health`` is
  the container healthcheck. It fails when the file is stale, the worker
  refused to start, or the last run ``failed`` (until a later run does not).
* **Schedule (FS-036).** One routine run a day (07:00 America/New_York by
  default): a trailing 30-day activity window, 90 days weekly, and a full,
  chunked, resumable reconcile monthly, on the first run or on demand
  (``once --window full``); see :mod:`.schedule`. Between routine runs a
  connection/account status poll (discovery only, never holdings) runs at
  most every six hours. Every run reads the trailing window first; a
  full-reconcile chunk incomplete three times in a row is recorded as a
  known gap (never complete) and skipped. Failures retry with exponential backoff and jitter;
  a kill-switch stop never retries. A run without progress for 30 minutes
  is stopped (watchdog) and the mirror lets another claimer take a run over
  only after the same 30 minutes. Health reports freshness (warn 36 h,
  escalate 72 h, :mod:`..portfolio_db.freshness`). Nothing a dashboard or
  API reader does can start a run: only this process schedules upstream work.
* Logs and the health file carry state/reason codes, timestamps and
  operational counts only: never secrets, account ids or financial values.
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import base64
import binascii
import importlib
import json
import logging
import os
import random
import re
import signal
import ssl
import stat
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..portfolio_db import freshness
from ..portfolio_db._migrate import PORTFOLIO_DATABASE
from ..portfolio_db.connector_control import (
    LOCKED_SECRET_PREFIX,
    ConnectorControl,
    ControlError,
    JobRequest,
    JobStatus,
    SyncBlocked,
    check_resources,
)
from ..portfolio_db.connector_control_mysql import MySqlControlRepository
from ..portfolio_db.erasure_ledger import LEDGER_ENV, TombstoneLedger, connector_refusal
from ..snaptrade_cache.repository import (
    TARGET_DATABASE as MIRROR_DATABASE,
    MirrorRepository,
    StoragePolicy,
)
from .credentials import PersonalApiKey
from .retry import ResilientReader, build_reader
from .schedule import (
    GAP_AFTER_ATTEMPTS,
    MAX_STATUS_POLL_HOURS,
    NON_STRIKE_REASONS,
    RETRYABLE,
    STUCK_AFTER,
    ScheduleState,
    ScheduleStateFile,
    Watchdog,
    add_gap,
    backoff,
    newer_full_progress,
    plan_kind,
    plan_windows,
    reconcile_due,
    subtract_range,
)
from .sync import PROVIDER, ShadowSync, SyncConfig, SyncReport
from .transport import Transport, UrllibTransport


def _optional_module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError:  # pragma: no cover - the other platform
        return None


fcntl: Any = _optional_module("fcntl")  # POSIX
msvcrt: Any = _optional_module("msvcrt")  # Windows

logger = logging.getLogger("portfolio_utils.snaptrade.worker")

__all__ = [
    "EXIT_CONFIG",
    "EXIT_FAILED",
    "EXIT_OK",
    "HEALTH_FIELDS",
    "ConnectorService",
    "ConnectorWorker",
    "HealthFile",
    "MirrorKeys",
    "MySqlAccountScope",
    "ScheduleQueue",
    "SingleFlight",
    "WorkerConfig",
    "WorkerRefused",
    "WorkerSecrets",
    "build_service",
    "check_environment",
    "db_connector",
    "load_secrets",
    "main",
    "next_run_at",
    "read_secret",
]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 78  # sysexits EX_CONFIG: refused configuration or secrets

DEFAULT_SECRETS_DIR = "/run/secrets"
DEFAULT_STATE_DIR = "/run/snaptrade-worker"
DEFAULT_DAILY_AT = "07:00"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_RESOURCES = "accounts,balances,positions,transactions"
DEFAULT_CAPACITY_GB = 20

#: Secret file names (compose secrets of the same names, see init_secrets.py).
CLIENT_ID_FILE = "snaptrade_client_id"
CONSUMER_KEY_FILE = "snaptrade_consumer_key"  # noqa: S105  # nosec B105
DB_PASSWORD_FILE = "snaptrade_sync_db_password"  # noqa: S105  # nosec B105
MIRROR_KEYS_FILE = "snaptrade_mirror_keys"
#: CA bundle (PEM) for ``PDP_SYNC_DB_TLS=verify``; not a secret, same mount.
DB_CA_FILE = "snaptrade_sync_db_ca"
DB_TLS_MODES = frozenset({"verify", "required", "disabled"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

ALLOWED_DATABASES = frozenset({PORTFOLIO_DATABASE, MIRROR_DATABASE})
MAX_SECRET_BYTES = 4096
HEARTBEAT_SECONDS = 60.0
#: ``health`` fails when the file is older than this (per state).
MAX_HEALTH_AGE = {
    "idle": timedelta(minutes=5),
    "blocked": timedelta(minutes=5),
    "running": timedelta(minutes=45),  # PRD 16: stuck after 30 min
}
OK_OUTCOMES = frozenset({"complete", "blocked", "in_flight"})
HEALTH_FIELDS = frozenset(
    {
        "state",
        "reason",
        "updated_at",
        "next_run_at",
        "last_run_at",
        "last_outcome",
        "last_success_at",
        "counters",
        "freshness",
        "window",
        "failures",
        "retry_at",
        "last_status_at",
        "known_gaps",
        "state_persisted",
        "state_issue",
    }
)
#: ``health`` fails after these last outcomes (until a later run succeeds).
UNHEALTHY_OUTCOMES = frozenset({"failed", "stuck"})
#: Status poll: connection and account metadata only, never holdings.
STATUS_RESOURCES = ("accounts",)
WINDOW_CHOICES = ("auto", "incremental", "reconcile_90", "full")

_EXPLICIT_SECRET_ENV = frozenset({"DB_PASSWORD", "MYSQL_PASSWORD"})
_SECRET_ENV_PREFIXES = ("SNAPTRADE", "PDP_")
_SECRET_ENV_MARKERS = ("KEY", "SECRET", "PASSWORD", "TOKEN", "CLIENT_ID")
_TLS_OVERRIDE_ENV = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "PYTHONHTTPSVERIFY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "SSLKEYLOGFILE",
        "OPENSSL_CONF",
    }
)
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# A secret-store name (``:`` excluded, so never a locked tombstone).
_CREDENTIAL_REF = re.compile(r"[A-Za-z0-9._-]{1,64}")
_TZ_NAME = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*$")
_KEY_ID = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_CODE = re.compile(r"^[a-z0-9_]{1,40}$")
_COUNTER = re.compile(r"^[a-z0-9_]{1,40}$")


class WorkerRefused(RuntimeError):
    """The worker refuses to start; ``code`` is a fixed category string.

    The message never contains a secret, a path or a setting value.
    """

    def __init__(self, code: str) -> None:
        """Store the category code."""
        super().__init__(f"snaptrade worker refused: {code}")
        self.code = code


# -- configuration -------------------------------------------------------------


def _absolute(value: str) -> bool:
    return value.startswith("/") or Path(value).is_absolute()


def _dir(env: Mapping[str, str], name: str, default: str) -> Path:
    value = env.get(name, "").strip() or default
    if not _absolute(value):
        raise WorkerRefused("config")
    return Path(value)


def _enabled(env: Mapping[str, str]) -> bool:
    return env.get("SNAPTRADE_WORKER_ENABLED", "").strip().lower() == "true"


@dataclass(frozen=True)
class WorkerConfig:  # pylint: disable=too-many-instance-attributes
    """Non-secret worker settings (environment, validated)."""

    enabled: bool
    owner_id: str = ""
    daily_at: time = time(7, 0)
    timezone: str = DEFAULT_TIMEZONE
    resources: tuple[str, ...] = ()
    secrets_dir: Path = Path(DEFAULT_SECRETS_DIR)
    state_dir: Path = Path(DEFAULT_STATE_DIR)
    db_host: str = ""
    db_port: int = 3306
    db_user: str = ""
    db_tls: str = "required"
    capacity_bytes: int = DEFAULT_CAPACITY_GB * 1024**3
    credential_ref: str = ""
    erasure_ledger: str = ""
    status_poll_hours: int = MAX_STATUS_POLL_HOURS

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> WorkerConfig:
        """Parse the settings; an enabled worker must be fully configured."""
        if not _enabled(env):
            return cls(enabled=False, state_dir=_state_dir(env))
        owner = env.get("SNAPTRADE_WORKER_OWNER_ID", "").strip()
        if not _UUID.fullmatch(owner):
            raise WorkerRefused("config")
        match = _HHMM.fullmatch(
            env.get("SNAPTRADE_WORKER_DAILY_AT", DEFAULT_DAILY_AT).strip()
        )
        if match is None:
            raise WorkerRefused("config")
        tz_name = env.get("SNAPTRADE_WORKER_TIMEZONE", DEFAULT_TIMEZONE).strip()
        _zone(tz_name)
        raw = env.get("SNAPTRADE_WORKER_RESOURCES", DEFAULT_RESOURCES)
        try:
            resources = check_resources(r.strip() for r in raw.split(",") if r.strip())
        except ControlError:
            raise WorkerRefused("config") from None
        credential_ref = env.get("SNAPTRADE_WORKER_CREDENTIAL_REF", "").strip()
        if not _CREDENTIAL_REF.fullmatch(credential_ref):
            raise WorkerRefused("config")
        ledger = env.get(LEDGER_ENV, "").strip()
        if not ledger or not Path(ledger).is_absolute():
            raise WorkerRefused("config")
        host = env.get("PDP_SYNC_DB_HOST", "").strip()
        user = env.get("PDP_SYNC_DB_USER", "").strip()
        if not host or not user:
            raise WorkerRefused("config")
        db_tls = env.get("PDP_SYNC_DB_TLS", "required").strip().lower()
        if db_tls not in DB_TLS_MODES:
            raise WorkerRefused("config")
        return cls(
            enabled=True,
            owner_id=owner,  # verbatim: owner_id is ascii_bin in MySQL
            daily_at=time(int(match.group(1)), int(match.group(2))),
            timezone=tz_name,
            resources=resources,
            secrets_dir=_dir(env, "SNAPTRADE_WORKER_SECRETS_DIR", DEFAULT_SECRETS_DIR),
            state_dir=_state_dir(env),
            db_host=host,
            db_port=_int(env.get("PDP_SYNC_DB_PORT", "3306"), 1, 65535),
            db_user=user,
            db_tls=db_tls,
            capacity_bytes=_int(
                env.get("SNAPTRADE_MIRROR_CAPACITY_GB", str(DEFAULT_CAPACITY_GB)),
                1,
                10000,
            )
            * 1024**3,
            credential_ref=credential_ref,
            erasure_ledger=ledger,
            status_poll_hours=_int(
                env.get(
                    "SNAPTRADE_WORKER_STATUS_POLL_HOURS", str(MAX_STATUS_POLL_HOURS)
                ),
                0,
                MAX_STATUS_POLL_HOURS,
            ),
        )


def _state_dir(env: Mapping[str, str]) -> Path:
    return _dir(env, "SNAPTRADE_WORKER_STATE_DIR", DEFAULT_STATE_DIR)


def _int(value: str, low: int, high: int) -> int:
    try:
        number = int(value.strip())
    except ValueError:
        raise WorkerRefused("config") from None
    if not low <= number <= high:
        raise WorkerRefused("config")
    return number


def _zone(name: str) -> ZoneInfo:
    if not _TZ_NAME.fullmatch(name) or ".." in name:
        raise WorkerRefused("config")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise WorkerRefused("config") from None


def check_environment(env: Mapping[str, str]) -> None:
    """Refuse secret values and TLS/proxy overrides in the environment.

    Only names are inspected for the decision; the error names the category,
    never the variable or its value.
    """
    for name, value in env.items():
        if not value:
            continue
        upper = name.upper()
        if upper.endswith(("_FILE", "_DIR")):
            continue
        if upper in _EXPLICIT_SECRET_ENV or (
            upper.startswith(_SECRET_ENV_PREFIXES)
            and any(m in upper for m in _SECRET_ENV_MARKERS)
        ):
            raise WorkerRefused("secret_in_env")
    for name, value in env.items():
        if value and name.upper() in _TLS_OVERRIDE_ENV:
            raise WorkerRefused("tls_override")


# -- secrets ---------------------------------------------------------------------


def read_secret(path: Path) -> str:
    """Return a single-line secret from a regular file (never logged)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise WorkerRefused("secret_missing") from None
    except OSError:
        raise WorkerRefused("secret_invalid") from None
    if not stat.S_ISREG(info.st_mode):
        raise WorkerRefused("secret_invalid")
    try:
        # O_NOFOLLOW (POSIX): a symlink swapped in after the lstat is refused;
        # the checks below run on the descriptor actually read.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise WorkerRefused("secret_invalid") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SECRET_BYTES:
            raise WorkerRefused("secret_invalid")
        if os.name == "posix" and info.st_mode & 0o007:
            raise WorkerRefused("secret_permissions")
        try:
            raw = handle.read(MAX_SECRET_BYTES + 1)
        except OSError:
            raise WorkerRefused("secret_invalid") from None
    if len(raw) > MAX_SECRET_BYTES:
        raise WorkerRefused("secret_invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkerRefused("secret_invalid") from None
    value = text.rstrip("\r\n")
    if not value.strip():
        raise WorkerRefused("secret_missing")
    if any(ch.isspace() for ch in value):
        raise WorkerRefused("secret_invalid")
    return value


def _b64(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    try:
        if "-" in value or "_" in value:
            return base64.urlsafe_b64decode(padded.encode("ascii"))
        return base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise WorkerRefused("mirror_keys_invalid") from None


class MirrorKeys:
    """Mirror payload :class:`KeyProvider` parsed from one secret line.

    Format: ``active=<id>;<id>=<base64 32 bytes>[;<old id>=...];addressing=
    <base64 >= 32 bytes>``. Old key ids stay readable after rotation.
    """

    __slots__ = ("_active", "_addressing", "_keys")

    def __init__(self, active: str, keys: Mapping[str, bytes], addressing: bytes):
        """Validate and store the key material."""
        if active not in keys or len(addressing) < 32:
            raise WorkerRefused("mirror_keys_invalid")
        if any(not _KEY_ID.fullmatch(k) or len(v) != 32 for k, v in keys.items()):
            raise WorkerRefused("mirror_keys_invalid")
        self._active = active
        self._keys = dict(keys)
        self._addressing = bytes(addressing)

    @classmethod
    def parse(cls, text: str) -> MirrorKeys:
        """Parse the secret line; any defect is ``mirror_keys_invalid``."""
        active, addressing = "", b""
        keys: dict[str, bytes] = {}
        for part in text.split(";"):
            name, sep, value = part.strip().partition("=")
            if not sep or not name or not value:
                raise WorkerRefused("mirror_keys_invalid")
            if name == "active":
                active = value
            elif name == "addressing":
                addressing = _b64(value)
            elif _KEY_ID.fullmatch(name) and name not in keys:
                keys[name] = _b64(value)
            else:
                raise WorkerRefused("mirror_keys_invalid")
        return cls(active, keys, addressing)

    def __repr__(self) -> str:
        """Return a redacted representation."""
        return "MirrorKeys(<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        """Refuse pickling."""
        raise TypeError("MirrorKeys cannot be pickled")

    def active_key_id(self) -> str:
        """See :class:`~portfolio_utils.snaptrade_cache.repository.KeyProvider`."""
        return self._active

    def encryption_key(self, key_id: str) -> bytes:
        """See :class:`~portfolio_utils.snaptrade_cache.repository.KeyProvider`."""
        return self._keys[key_id]

    def addressing_key(self) -> bytes:
        """See :class:`~portfolio_utils.snaptrade_cache.repository.KeyProvider`."""
        return self._addressing


@dataclass(frozen=True, repr=False)
class WorkerSecrets:
    """The worker's secrets, read from files. Never printable."""

    api_key: PersonalApiKey
    db_password: str = field(repr=False)
    keys: MirrorKeys

    def __repr__(self) -> str:
        """Return a redacted representation."""
        return "WorkerSecrets(<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        """Refuse pickling."""
        raise TypeError("WorkerSecrets cannot be pickled")


def load_secrets(config: WorkerConfig) -> WorkerSecrets:
    """Read the four worker secret files (and nothing else)."""
    folder = config.secrets_dir
    client_id = read_secret(folder / CLIENT_ID_FILE)
    consumer_key = read_secret(folder / CONSUMER_KEY_FILE)
    password = read_secret(folder / DB_PASSWORD_FILE)
    keys = MirrorKeys.parse(read_secret(folder / MIRROR_KEYS_FILE))
    try:
        api_key = PersonalApiKey(client_id=client_id, consumer_key=consumer_key)
    except ValueError:
        raise WorkerRefused("secret_invalid") from None
    return WorkerSecrets(api_key=api_key, db_password=password, keys=keys)


# -- database --------------------------------------------------------------------


def _db_tls_kwargs(config: WorkerConfig) -> dict[str, Any]:
    """PyMySQL TLS settings for ``PDP_SYNC_DB_TLS``.

    ``required`` (default): TLS is mandatory (no plaintext fallback), server
    certificate not verified. ``verify``: TLS mandatory, certificate and host
    name verified against the CA bundle mounted as ``snaptrade_sync_db_ca``.
    ``disabled``: plain TCP, accepted only for a loopback host.

    PyMySQL treats an empty ``ssl`` dict as "no options" and silently falls
    back to PREFERRED (plaintext if the server or a network attacker declines
    TLS), so every TLS mode passes a non-empty dict.
    """
    if config.db_tls == "disabled":
        if config.db_host not in LOOPBACK_HOSTS:
            raise WorkerRefused("db_tls_disabled_non_loopback")
        return {"ssl_disabled": True}
    if config.db_tls == "verify":
        ca = config.secrets_dir / DB_CA_FILE
        try:
            info = os.stat(ca)
        except OSError:
            raise WorkerRefused("db_tls_ca_missing") from None
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise WorkerRefused("db_tls_ca_missing")
        return {
            "ssl": {
                "ca": str(ca),
                "check_hostname": True,
                "verify_mode": ssl.CERT_REQUIRED,
            }
        }
    return {"ssl": {"check_hostname": False, "verify_mode": ssl.CERT_NONE}}


def db_connector(config: WorkerConfig, password: str) -> Callable[[str], Any]:
    """Return ``connect(database)`` for the two worker databases only (lazy)."""
    tls = _db_tls_kwargs(config)

    def connect(database: str) -> Any:
        if database not in ALLOWED_DATABASES:
            raise WorkerRefused("db_target")
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return pymysql.connect(
            host=config.db_host,
            port=config.db_port,
            user=config.db_user,
            password=password,
            database=database,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=60,
            write_timeout=60,
            autocommit=False,
            **tls,
        )

    return connect


_SCOPE_SQL = (
    "SELECT remote_account_id FROM account_source_links "
    "WHERE owner_id = %s AND binding_id = %s AND source_kind = 'snaptrade' "
    "AND link_state = 'included' AND effective_to IS NULL "
    "AND account_id IS NOT NULL AND remote_account_id IS NOT NULL"
)


class MySqlAccountScope:  # pylint: disable=too-few-public-methods
    """FS-016 account scope read from ``openbb_portfolio.account_source_links``.

    ``pdp_sync_writer`` has SELECT on that table (privileges.md section 2).
    """

    def __init__(self, connect: Callable[[str], Any]) -> None:
        """Bind the connection factory."""
        self._connect = connect

    def included_remote_accounts(
        self, owner_id: str, binding_id: str
    ) -> frozenset[str]:
        """Return remote ids with an open ``included`` link for the binding."""
        conn = self._connect(PORTFOLIO_DATABASE)
        try:
            cur = conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != PORTFOLIO_DATABASE:
                raise WorkerRefused("db_target")
            cur.execute(_SCOPE_SQL, (owner_id, binding_id))
            return frozenset(str(r[0]) for r in cur.fetchall())
        finally:
            conn.close()


class ScheduleQueue:
    """:class:`JobQueue` for the worker's own scheduled jobs (run in process).

    The job is executed immediately by the same process, so the queue only
    keeps the last request for the gate's bookkeeping.
    """

    def __init__(self) -> None:
        """Start empty."""
        self.last: JobRequest | None = None

    def enqueue(self, request: JobRequest) -> None:
        """Record the request; never fetches."""
        self.last = request

    def get(self, owner_id: str, job_id: str) -> JobStatus | None:
        """Jobs are not tracked here (the mirror's sync runs are)."""
        del owner_id, job_id
        return None

    def count_queued(self, owner_id: str, provider: str) -> int:
        """Nothing waits: the job runs at once."""
        del owner_id, provider
        return 0

    def last_success(
        self, owner_id: str, provider: str
    ) -> tuple[datetime | None, datetime | None]:
        """Not tracked here."""
        del owner_id, provider
        return None, None


@dataclass(frozen=True, repr=False)
class ConnectorService:
    """The wired read stack, control gate and shadow sync."""

    reader: ResilientReader
    control: ConnectorControl
    mirror: MirrorRepository
    sync: Callable[[JobRequest], SyncReport]

    def __repr__(self) -> str:
        """Return a redacted representation."""
        return "ConnectorService(<redacted>)"


def build_service(
    config: WorkerConfig,
    secrets: WorkerSecrets,
    *,
    connect: Callable[[str], Any] | None = None,
    transport: Transport | None = None,
) -> ConnectorService:
    """Wire the worker; nothing connects or fetches until a run starts."""
    connect = connect or db_connector(config, secrets.db_password)
    reader = build_reader(secrets.api_key, transport=transport or UrllibTransport())
    control = ConnectorControl(
        MySqlControlRepository(connect=connect, database=PORTFOLIO_DATABASE),
        ScheduleQueue(),
    )
    mirror = MirrorRepository(
        lambda: connect(MIRROR_DATABASE),
        secrets.keys,
        StoragePolicy(capacity_bytes=config.capacity_bytes),
    )
    shadow = ShadowSync(
        reader,
        mirror,
        control,
        MySqlAccountScope(connect),
        # A stale run is taken over only after the same 30 minutes the
        # watchdog allows a live run without progress (FS-036).
        config=SyncConfig(stale_after_seconds=int(STUCK_AFTER.total_seconds())),
    )
    return ConnectorService(reader, control, mirror, shadow.run)


# -- schedule, health, single flight ---------------------------------------------


def next_run_at(now: datetime, daily_at: time, tz_name: str) -> datetime:
    """Return the next daily run (UTC), strictly after ``now``."""
    zone = _zone(tz_name)
    local = now.astimezone(zone)
    candidate = datetime.combine(local.date(), daily_at, tzinfo=zone)
    if candidate <= local:
        candidate = datetime.combine(
            local.date() + timedelta(days=1), daily_at, tzinfo=zone
        )
    return candidate.astimezone(timezone.utc)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _code(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if _CODE.fullmatch(text) else "other"


class HealthFile:
    """Atomic, mode-600 JSON status file with allowlisted fields only."""

    def __init__(self, path: Path, clock: Callable[[], datetime] | None = None):
        """Bind the path; fields persist across writes in this process."""
        self.path = Path(path)
        self._clock = clock or _utcnow
        self._data: dict[str, Any] = {
            "state": None,
            "reason": None,
            "last_success_at": None,
            "counters": {},
        }

    def write(self, **fields: Any) -> None:
        """Merge ``fields`` and rewrite the file (I/O errors are logged)."""
        unknown = set(fields) - HEALTH_FIELDS
        if unknown:
            raise ValueError("unknown health field")
        if "counters" in fields:
            fields["counters"] = {
                str(k): int(v)
                for k, v in dict(fields["counters"] or {}).items()
                if _COUNTER.fullmatch(str(k)) and isinstance(v, int)
            }
        for name in ("state", "reason", "last_outcome"):
            if name in fields:
                fields[name] = _code(fields[name])
        self._data.update(fields)
        self._data["updated_at"] = self._clock().isoformat()
        text = json.dumps(self._data, sort_keys=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp, self.path)
        except OSError:
            logger.warning("snaptrade worker: health file not writable")

    @staticmethod
    def check(path: Path, now: datetime | None = None) -> bool:
        """Return True when the file reports a healthy, fresh state."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            updated = datetime.fromisoformat(data["updated_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        limit = MAX_HEALTH_AGE.get(str(data.get("state")))
        if limit is None:
            return False
        # A failed last run (DB/control unavailable, internal error) reports
        # unhealthy until the next run that does not fail.
        if data.get("last_outcome") in UNHEALTHY_OUTCOMES:
            return False
        # Schedule state that cannot be persisted is unhealthy (FS-036).
        if data.get("state_persisted") is False:
            return False
        return (now or _utcnow()) - updated <= limit


class SingleFlight:
    """Non-blocking exclusive lock file (one run per container at a time)."""

    def __init__(self, path: Path) -> None:
        """Bind the lock path."""
        self._path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Return True when this holder now owns the lock."""
        if self._fd is not None:
            return False
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows only
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        """Release the lock if held."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows only
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


class ConnectorWorker:  # pylint: disable=too-many-instance-attributes
    """Scheduled shadow sync: windows, backoff, stuck runs, kill switch, health."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        config: WorkerConfig,
        *,
        control: Any,
        sync: Callable[..., SyncReport],
        health: HealthFile,
        lock: SingleFlight,
        clock: Callable[[], datetime] | None = None,
        schedule: ScheduleStateFile | None = None,
        rng: Callable[[], float] | None = None,
        daemon: bool = True,
    ) -> None:
        """Bind the gate, the sync callable, the health/state files and the lock.

        ``sync(job, window=..., watchdog=...)`` is :meth:`ShadowSync.run`.
        ``daemon=False`` (the ``once`` command) never touches the daemon's
        state or health files when the daemon holds the lock.
        """
        self._config = config
        self._control = control
        self._sync = sync
        self._health = health
        self._lock = lock
        self._clock = clock or _utcnow
        self._schedule = schedule or ScheduleStateFile(
            config.state_dir / "schedule.json"
        )
        self._rng = rng or random.SystemRandom().random
        self._daemon = daemon
        self._next_run: Callable[[datetime], datetime] = lambda now: next_run_at(
            now, config.daily_at, config.timezone
        )
        self._status_base: datetime | None = None
        self._last_beat: datetime | None = None
        #: The state this process last decided on; wins over the file, so a
        #: failed write can never reset backoff or the full-reconcile clock.
        self._memory: ScheduleState | None = None
        self.state_persisted = True

    # -- schedule state ------------------------------------------------------------

    def _load(self, now: datetime) -> ScheduleState:
        """Load the file under this process's memory; drop future dates."""
        state = self._schedule.load()
        if self._memory is not None:
            mem = self._memory
            # Memory wins; only success timestamps another process (``once``)
            # may have advanced are taken from the file when newer.
            newer = {
                name: max(d for d in (getattr(mem, name), getattr(state, name)) if d)
                for name in _SUCCESS_FIELDS
                if getattr(mem, name) or getattr(state, name)
            }
            saved, _ = state.clamped(now)  # a future-dated file cannot win
            state = newer_full_progress(mem, saved).with_(**newer)
        state, dropped = state.clamped(now)
        if dropped:
            logger.warning(
                "snaptrade worker: %d future date(s) in schedule state ignored",
                len(dropped),
            )
        return state

    def _save(self, state: ScheduleState) -> None:
        self._memory = state
        self.state_persisted = self._schedule.save(state)

    # -- one data run ------------------------------------------------------------

    def run_once(self, window: str = "auto") -> str:
        """Run one scheduled data job (``window``: a kind or ``auto``)."""
        if window not in WINDOW_CHOICES:
            raise ValueError("unknown window kind")
        if not self._lock.acquire():
            logger.info("snaptrade worker: run skipped (in_flight)")
            if not self._daemon:
                return "in_flight"  # the daemon owns the state: leave it alone
            now = self._clock()
            return self._finish(self._load(now), "in_flight", "in_flight", {}, None)
        try:
            return self._run(window)
        finally:
            self._lock.release()

    def _run(self, requested: str) -> str:  # pylint: disable=too-many-locals
        now = self._clock()
        state = self._load(now)
        kind = plan_kind(state, now, requested)
        today = now.astimezone(timezone.utc).date()
        has_activity = "transactions" in self._config.resources
        self._health.write(
            state="running", reason=None, last_run_at=now.isoformat(), window=kind
        )
        counters: dict[str, int] = {}
        # 1. Recent data first, every run (never starved by an old chunk).
        weekly = kind == "reconcile_90" or reconcile_due(state, now)
        trailing = "reconcile_90" if weekly else "incremental"
        first = plan_windows(trailing, today)[0] if has_activity else None
        outcome, reason = self._job(
            self._config.resources,
            None if first is None else (first.start, first.end),
            counters,
        )
        if outcome == "complete":
            done = {"last_success_at": now, "last_incremental_at": now}
            if trailing == "reconcile_90":
                done["last_reconcile_at"] = now
            state = state.with_(**done)
        # 2. Full reconcile chunks (activity only), resumable.
        if kind == "full" and has_activity and outcome in ("complete", "incomplete"):
            state, chunk = self._chunks(state, today, now, counters)
            if outcome == "complete" and chunk is not None:
                outcome, reason = chunk
        return self._finish(state, outcome, reason, counters, kind)

    def _chunks(
        self,
        state: ScheduleState,
        today: date,
        now: datetime,
        counters: dict[str, int],
    ) -> tuple[ScheduleState, tuple[str, str | None] | None]:
        """Fetch full-history chunks from the cursor; record repeated gaps."""
        state = state.with_(last_full_attempt_at=now)
        chunks = plan_windows("full", today, state.full_cursor)
        for index, chunk in enumerate(chunks):
            following = chunks[index + 1].end if index + 1 < len(chunks) else None
            got, why = self._job(("transactions",), (chunk.start, chunk.end), counters)
            if got == "complete":
                gaps = subtract_range(state.gaps, chunk.start, chunk.end)
                state = state.with_(full_cursor=following, chunk_attempts=0, gaps=gaps)
            elif got == "failed" and why in NON_STRIKE_REASONS:
                return state, (got, why)  # throttled/slow: not the chunk's fault
            elif got in ("incomplete", "failed"):
                attempts = state.chunk_attempts + 1
                if attempts < GAP_AFTER_ATTEMPTS:
                    return state.with_(chunk_attempts=attempts), (got, why)
                # Persistently incomplete: a recorded known gap, never complete.
                gaps = add_gap(state.gaps, chunk.start, chunk.end)
                state = state.with_(full_cursor=following, chunk_attempts=0, gaps=gaps)
                logger.warning(
                    "snaptrade worker: full-reconcile chunk recorded as a known gap"
                )
            else:
                return state, (got, why)
            self._save(state)  # resumable after a crash
        state = state.with_(
            full_cursor=None, chunk_attempts=0, last_full_at=now, last_reconcile_at=now
        )
        return state, None

    def _job(
        self,
        resources: tuple[str, ...],
        window: tuple[date, date] | None,
        counters: dict[str, int],
    ) -> tuple[str, str | None]:
        outcome, reason, got = self._one(resources, window)
        for name, value in got.items():
            counters[name] = counters.get(name, 0) + value
        return outcome, reason

    def _one(
        self, resources: tuple[str, ...], window: tuple[date, date] | None
    ) -> tuple[str, str | None, dict[str, int]]:
        """Ask the gate (kill switch), then run one sync job."""
        try:
            job = self._control.request_sync(
                self._config.owner_id, PROVIDER, resources, requested_by="schedule"
            )
        except SyncBlocked as exc:
            return "blocked", exc.reason, {}
        except ControlError:
            return "blocked", "control_refused", {}
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "snaptrade worker: control gate unavailable (%s)", type(exc).__name__
            )
            return "failed", "control_unavailable", {}
        outcome, reason = self._credential_check(job)
        if outcome != "ok":
            return outcome, reason, {}
        watchdog = Watchdog(self._clock, STUCK_AFTER, self._beat)
        try:
            report = self._sync(job, window=window, watchdog=watchdog)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("snaptrade worker: sync failed (%s)", type(exc).__name__)
            return "failed", "internal_error", {}
        return report.outcome, report.reason, dict(report.counters)

    def _beat(self) -> None:
        """Progress seen: refresh the health heartbeat (at most once a minute)."""
        now = self._clock()
        last = self._last_beat
        if last is None or (now - last).total_seconds() >= HEARTBEAT_SECONDS:
            self._last_beat = now
            self._health.write()

    def _finish(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        state: ScheduleState,
        outcome: str,
        reason: str | None,
        counters: Mapping[str, int],
        kind: str | None,
    ) -> str:
        """Advance retry/backoff state, write health, return the outcome."""
        del kind  # success timestamps were set where each window completed
        now = self._clock()
        if outcome == "complete":
            state = state.with_(failures=0, retry_at=None, in_flight_since=None)
        elif outcome in RETRYABLE:
            failures = state.failures + 1
            since = None
            if outcome == "in_flight":
                # Another run holds the lock/claim. Past the stuck timeout the
                # mirror lets the next claim take it over; flag it until then.
                since = state.in_flight_since or now
                if now - since >= STUCK_AFTER:
                    outcome, reason = "stuck", "stuck_run"
            state = state.with_(
                failures=failures,
                retry_at=now + backoff(failures, self._rng),
                in_flight_since=since,
            )
        else:
            # blocked / paused / cancelled: the kill switch or consent said
            # stop. Never retry; the next scheduled slot asks the gate again.
            state = state.with_(retry_at=None, in_flight_since=None)
        self._save(state)
        # Keep the real reason; report the persistence problem beside it (#1620).
        issue = None if self.state_persisted else "state_not_persisted"
        reason = reason or issue
        self._health.write(
            state="blocked" if outcome == "blocked" else "idle",
            reason=reason,
            last_outcome=outcome,
            counters=dict(counters),
            failures=state.failures,
            retry_at=_iso(state.retry_at),
            last_success_at=_iso(state.last_success_at),
            freshness=freshness.classify(state.last_success_at, now),
            known_gaps=len(state.gaps),
            state_persisted=self.state_persisted,
            state_issue=issue,
        )
        logger.info(
            "snaptrade worker: run %s (%s)", _code(outcome), _code(reason) or "-"
        )
        return outcome

    def _credential_check(self, job: JobRequest) -> tuple[str, str | None]:
        """Refuse when the binding no longer names this worker's credential."""
        try:
            ref = self._control.repo.binding_secret_ref(job.owner_id, job.binding_id)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "snaptrade worker: control gate unavailable (%s)", type(exc).__name__
            )
            return "failed", "control_unavailable"
        if ref is not None and ref.startswith(LOCKED_SECRET_PREFIX):
            return "blocked", "credential_locked"
        if ref != self._config.credential_ref:
            return "blocked", "credential_mismatch"
        # FS-039: restore fence, then erased binding / credential name
        try:
            ledger = (
                TombstoneLedger(self._config.erasure_ledger)
                if self._config.erasure_ledger
                else None
            )
            reason = connector_refusal(
                ledger,
                self._control.repo,
                job.owner_id,
                job.provider,
                job.binding_id,
                self._config.credential_ref,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "snaptrade worker: erasure fence unavailable (%s)", type(exc).__name__
            )
            return "failed", "control_unavailable"
        if reason is not None:
            return "blocked", reason
        return "ok", None

    # -- status poll ---------------------------------------------------------------

    def poll_status(self) -> str:
        """Read connection/account metadata only (never holdings or activity)."""
        if not set(STATUS_RESOURCES) <= set(self._config.resources):
            return "skipped"
        if not self._lock.acquire():
            return "in_flight"
        try:
            outcome, reason, _counters = self._one(STATUS_RESOURCES, None)
        finally:
            self._lock.release()
        now = self._clock()
        state = self._load(now).with_(last_status_at=now)
        self._save(state)
        self._health.write(
            last_status_at=now.isoformat(),
            freshness=freshness.classify(state.last_success_at, now),
            state_persisted=self.state_persisted,
        )
        logger.info(
            "snaptrade worker: status poll %s (%s)",
            _code(outcome),
            _code(reason) or "-",
        )
        return outcome

    # -- the loop ------------------------------------------------------------------

    def _next_due(self, now: datetime) -> tuple[datetime, str]:
        """Return ``(when, kind)``: the earliest daily run, retry or status poll."""
        due, kind = self._next_run(now), "data"
        state = self._load(now)
        if state.retry_at is not None and state.retry_at < due:
            due = max(state.retry_at, now)
        hours = self._config.status_poll_hours
        if hours and set(STATUS_RESOURCES) <= set(self._config.resources):
            base = state.last_status_at or self._status_base or now
            status_due = base + timedelta(hours=hours)
            if status_due < due:
                due, kind = max(status_due, now), "status"
        return due, kind

    def serve(
        self,
        stop: threading.Event,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        """Run on the schedule until ``stop`` is set."""
        wait = wait or stop.wait
        self._status_base = self._clock()
        while not stop.is_set():
            due, kind = self._next_due(self._clock())
            self._health.write(state="idle", next_run_at=due.isoformat())
            interrupted = False
            while not stop.is_set():
                remaining = (due - self._clock()).total_seconds()
                if remaining <= 0:
                    break
                if wait(min(HEARTBEAT_SECONDS, remaining)):
                    interrupted = True
                    break
                self._health.write()  # heartbeat
            if interrupted or stop.is_set():
                break
            if kind == "status":
                self.poll_status()
            else:
                self.run_once()
            if wait(1.0):  # never spin, even with a degenerate schedule
                break
        self._health.write(state="stopped")
        logger.info("snaptrade worker: stopped")


_SUCCESS_FIELDS = (
    "last_success_at",
    "last_incremental_at",
    "last_reconcile_at",
    "last_full_at",
)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


# -- command line ----------------------------------------------------------------


class _QuietParser(argparse.ArgumentParser):
    """Argument errors never echo the offending values (they may be secrets)."""

    def error(self, message: str) -> NoReturn:
        del message
        self.exit(2, "snaptrade worker: invalid arguments (see --help)\n")


def _parser() -> argparse.ArgumentParser:
    parser = _QuietParser(
        prog="python -m portfolio_utils.snaptrade.worker",
        description=(
            "SnapTrade connector worker. Settings come from the environment, "
            "secrets only from files; there are no secret arguments."
        ),
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=("run", "once", "check", "health"),
        help="run: daily schedule (default); once: one run now; "
        "check: validate settings and secrets offline; health: exit 0 if healthy",
    )
    parser.add_argument(
        "--window",
        default="auto",
        choices=WINDOW_CHOICES,
        help="activity window for 'once' (default: the schedule's choice)",
    )
    return parser


def _install_signals(stop: threading.Event) -> None:
    def handler(signum: int, frame: Any) -> None:
        del signum, frame
        stop.set()

    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, handler)


def main(
    argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None
) -> int:
    """Run the command-line entry point; returns the exit status."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parser().parse_args(argv)
    env = dict(os.environ if env is None else env)
    try:
        state_dir = _state_dir(env)
    except WorkerRefused:
        state_dir = Path(DEFAULT_STATE_DIR)
    health_path = state_dir / "health.json"
    if args.command == "health":
        return EXIT_OK if HealthFile.check(health_path) else EXIT_FAILED
    health = HealthFile(health_path)
    try:
        check_environment(env)
        config = WorkerConfig.from_env(env)
        if not config.enabled:
            health.write(state="disabled", reason="not_enabled")
            logger.info("snaptrade worker: disabled (SNAPTRADE_WORKER_ENABLED)")
            return EXIT_OK
        secrets = load_secrets(config)
        service = build_service(config, secrets)
    except WorkerRefused as exc:
        health.write(state="refused", reason=exc.code)
        logger.error("snaptrade worker: refused (%s)", exc.code)
        return EXIT_CONFIG
    if args.command == "check":
        logger.info("snaptrade worker: configuration and secrets OK")
        return EXIT_OK
    worker = ConnectorWorker(
        config,
        control=service.control,
        sync=service.sync,
        health=health,
        lock=SingleFlight(state_dir / "worker.lock"),
        daemon=args.command != "once",
    )
    if args.command == "once":
        outcome = worker.run_once(args.window)
        if outcome not in OK_OUTCOMES or not worker.state_persisted:
            return EXIT_FAILED
        return EXIT_OK
    stop = threading.Event()
    _install_signals(stop)
    logger.info("snaptrade worker: scheduled daily")
    worker.serve(stop)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

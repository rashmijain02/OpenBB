"""FS-023 (#1564): isolated SnapTrade connector worker service.

Offline only (the autouse FS-006 harness blocks sockets and kills DB access).
Covers the config, secret-file loading and refusal paths, the schedule, the
health file, single flight and the FS-017 kill switch. The shadow sync itself
(FS-024) has its own suite; here it is a fake callable.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D101, D102, D103, S101, S105, S106
from __future__ import annotations

import base64
import json
import logging
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db.connector_control import (
    Binding,
    ConnectorControl,
    ConsentRecord,
    InMemoryControlRepository,
)
from portfolio_utils.snaptrade import worker as w
from portfolio_utils.snaptrade.sync import SyncReport
from portfolio_utils.snaptrade.transport import UrllibTransport

from .adapter_support import CANARY_CLIENT_ID, CANARY_CONSUMER_KEY

OWNER = "0b5f0c1e-1111-4111-8111-111111111111"
BINDING = "11111111-1111-4111-8111-111111111111"
CONSENT = "22222222-2222-4222-8222-222222222222"
DB_PASSWORD_CANARY = "CANARY-DB-PASSWORD-0000"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _b64(n: int, fill: int) -> str:
    return base64.b64encode(bytes([fill]) * n).decode()


KEYS_TEXT = f"active=k1;k1={_b64(32, 1)};addressing={_b64(32, 2)}"


CRED_REF = "snaptrade-key-1"  # secret-store name (FS-038), never a value


def _env(tmp_path: Path, **over: str) -> dict[str, str]:
    env = {
        "SNAPTRADE_WORKER_ENABLED": "true",
        "SNAPTRADE_WORKER_OWNER_ID": OWNER,
        "SNAPTRADE_WORKER_CREDENTIAL_REF": CRED_REF,
        "SNAPTRADE_WORKER_SECRETS_DIR": str(tmp_path / "secrets"),
        "SNAPTRADE_WORKER_STATE_DIR": str(tmp_path / "state"),
        "PDP_SYNC_DB_HOST": "127.0.0.1",
        "PDP_SYNC_DB_PORT": "1",
        "PDP_SYNC_DB_USER": "pdp_sync_writer",
        # FS-039: the empty tombstone ledger the tests conftest creates
        "PDP_ERASURE_LEDGER": os.environ["PDP_ERASURE_LEDGER"],
    }
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def _write_secrets(tmp_path: Path, **over: str | None) -> Path:
    values = {
        "snaptrade_client_id": CANARY_CLIENT_ID,
        "snaptrade_consumer_key": CANARY_CONSUMER_KEY,
        "snaptrade_sync_db_password": DB_PASSWORD_CANARY,
        "snaptrade_mirror_keys": KEYS_TEXT,
    }
    values.update(over)
    folder = tmp_path / "secrets"
    folder.mkdir(exist_ok=True)
    for name, value in values.items():
        if value is not None:
            path = folder / name
            path.write_text(value, encoding="utf-8")
            if os.name == "posix":
                path.chmod(0o600)
    return folder


def _health(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "state" / "health.json").read_text("utf-8"))


def _assert_no_secret(text: str) -> None:
    for canary in (
        CANARY_CLIENT_ID,
        CANARY_CONSUMER_KEY,
        DB_PASSWORD_CANARY,
        _b64(32, 1),
        _b64(32, 2),
    ):
        assert canary not in text


# --- config -------------------------------------------------------------------
def test_disabled_by_default():
    cfg = w.WorkerConfig.from_env({})
    assert cfg.enabled is False


@pytest.mark.parametrize("value", ["", "false", "0", "no", "TRUE ", "enabled", "yes"])
def test_only_exact_true_enables(tmp_path, value):
    cfg = w.WorkerConfig.from_env(_env(tmp_path, SNAPTRADE_WORKER_ENABLED=value))
    assert cfg.enabled is (value == "TRUE ")  # trimmed, case-insensitive "true"


def test_enabled_config_defaults(tmp_path):
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    assert cfg.enabled and cfg.owner_id == OWNER
    assert cfg.daily_at == time(7, 0)
    assert cfg.timezone == "America/New_York"
    assert cfg.resources == ("accounts", "balances", "positions", "transactions")
    assert cfg.db_port == 1 and cfg.db_user == "pdp_sync_writer"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SNAPTRADE_WORKER_OWNER_ID", ""),
        ("SNAPTRADE_WORKER_OWNER_ID", "owner-1"),
        ("SNAPTRADE_WORKER_DAILY_AT", "25:00"),
        ("SNAPTRADE_WORKER_DAILY_AT", "7am"),
        ("SNAPTRADE_WORKER_TIMEZONE", "Mars/Olympus"),
        ("SNAPTRADE_WORKER_TIMEZONE", "../../etc/passwd"),
        ("SNAPTRADE_WORKER_RESOURCES", "positions,orders"),
        ("SNAPTRADE_WORKER_RESOURCES", "positions,recent_orders"),
        ("SNAPTRADE_WORKER_RESOURCES", ""),
        ("PDP_SYNC_DB_HOST", ""),
        ("PDP_SYNC_DB_USER", ""),
        ("PDP_SYNC_DB_PORT", "x"),
        ("PDP_SYNC_DB_PORT", "70000"),
        ("SNAPTRADE_MIRROR_CAPACITY_GB", "0"),
        ("SNAPTRADE_WORKER_SECRETS_DIR", "relative/secrets"),
    ],
)
def test_enabled_config_refuses_bad_values(tmp_path, key, value):
    with pytest.raises(w.WorkerRefused) as exc:
        w.WorkerConfig.from_env(_env(tmp_path, **{key: value}))
    assert exc.value.code == "config"


def test_config_never_falls_back_to_shared_db_settings(tmp_path):
    env = _env(tmp_path, PDP_SYNC_DB_HOST="", PDP_SYNC_DB_USER="")
    env.update({"DB_HOST": "10.9.9.9", "DB_USER": "fmp_user", "MYSQL_HOST": "x"})
    with pytest.raises(w.WorkerRefused):
        w.WorkerConfig.from_env(env)


# --- environment refusals -----------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "SNAPTRADE_CONSUMER_KEY",
        "SNAPTRADE_CLIENT_ID",
        "SNAPTRADE_API_KEY",
        "SNAPTRADE_MIRROR_KEYS",
        "PDP_SYNC_DB_PASSWORD",
        "PDP_MIRROR_DB_PASSWORD",
        "PDP_PORTFOLIO_DB_PASSWORD",
        "DB_PASSWORD",
        "MYSQL_PASSWORD",
        "snaptrade_consumer_key",
    ],
)
def test_secret_values_in_env_are_refused(tmp_path, name):
    env = _env(tmp_path, **{name: CANARY_CONSUMER_KEY})
    with pytest.raises(w.WorkerRefused) as exc:
        w.check_environment(env)
    assert exc.value.code == "secret_in_env"
    _assert_no_secret(str(exc.value) + repr(exc.value))


def test_file_pointers_and_blank_values_are_allowed(tmp_path):
    env = _env(tmp_path, DB_PASSWORD="", DB_PASSWORD_FILE="/run/secrets/db_password")
    w.check_environment(env)  # no raise


@pytest.mark.parametrize(
    "name",
    [
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "ALL_PROXY",
        "PYTHONHTTPSVERIFY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "SSLKEYLOGFILE",
        "OPENSSL_CONF",
    ],
)
def test_proxy_and_tls_overrides_are_refused(tmp_path, name):
    with pytest.raises(w.WorkerRefused) as exc:
        w.check_environment(_env(tmp_path, **{name: "x"}))
    assert exc.value.code == "tls_override"


def test_cli_has_no_secret_arguments(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        w.main(["run", "--consumer-key", CANARY_CONSUMER_KEY], env=_env(tmp_path))
    assert exc.value.code == 2
    _assert_no_secret(capsys.readouterr().err)


# --- secret files -------------------------------------------------------------
def test_read_secret_strips_one_trailing_newline(tmp_path):
    path = tmp_path / "s"
    path.write_text("abc\n", encoding="utf-8")
    assert w.read_secret(path) == "abc"


@pytest.mark.parametrize("content", [None, "", "\n", "  \n"])
def test_missing_or_blank_secret_is_refused(tmp_path, content):
    path = tmp_path / "s"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(w.WorkerRefused) as exc:
        w.read_secret(path)
    assert exc.value.code == "secret_missing"


@pytest.mark.parametrize("content", ["a\nb", "a b", "x" * 5000])
def test_malformed_secret_is_refused_without_echo(tmp_path, content):
    path = tmp_path / "s"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(w.WorkerRefused) as exc:
        w.read_secret(path)
    assert exc.value.code == "secret_invalid"
    assert content[:3] not in str(exc.value).replace("secret", "")


def test_directory_is_not_a_secret(tmp_path):
    with pytest.raises(w.WorkerRefused) as exc:
        w.read_secret(tmp_path)
    assert exc.value.code == "secret_invalid"


def test_symlinked_secret_is_refused(tmp_path):
    real = tmp_path / "real"
    real.write_text("abc", encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    with pytest.raises(w.WorkerRefused) as exc:
        w.read_secret(link)
    assert exc.value.code == "secret_invalid"


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes only")
def test_world_readable_secret_is_refused(tmp_path):
    path = tmp_path / "s"
    path.write_text("abc", encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(w.WorkerRefused) as exc:
        w.read_secret(path)
    assert exc.value.code == "secret_permissions"


def test_load_secrets_reads_only_the_four_named_files(tmp_path):
    folder = _write_secrets(tmp_path)
    (folder / "db_password").write_text("unrelated", encoding="utf-8")
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    secrets = w.load_secrets(cfg)
    assert secrets.api_key.client_id == CANARY_CLIENT_ID
    assert secrets.api_key.consumer_key() == CANARY_CONSUMER_KEY
    assert secrets.keys.active_key_id() == "k1"
    assert len(secrets.keys.encryption_key("k1")) == 32
    _assert_no_secret(repr(secrets) + str(secrets))


@pytest.mark.parametrize(
    "name",
    [
        "snaptrade_client_id",
        "snaptrade_consumer_key",
        "snaptrade_sync_db_password",
        "snaptrade_mirror_keys",
    ],
)
def test_each_missing_secret_is_refused(tmp_path, name):
    _write_secrets(tmp_path, **{name: ""})
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    with pytest.raises(w.WorkerRefused) as exc:
        w.load_secrets(cfg)
    assert exc.value.code == "secret_missing"


@pytest.mark.parametrize(
    "text",
    [
        f"k1={_b64(32, 1)};addressing={_b64(32, 2)}",  # no active
        f"active=k2;k1={_b64(32, 1)};addressing={_b64(32, 2)}",  # unknown active
        f"active=k1;k1={_b64(16, 1)};addressing={_b64(32, 2)}",  # short key
        f"active=k1;k1={_b64(32, 1)};addressing={_b64(16, 2)}",  # short addressing
        f"active=k1;k1={_b64(32, 1)}",  # no addressing
        "active=k1;k1=!!!;addressing=???",  # not base64
        f"active=k/1;k/1={_b64(32, 1)};addressing={_b64(32, 2)}",  # bad id
    ],
)
def test_bad_mirror_keys_are_refused_without_echo(text):
    with pytest.raises(w.WorkerRefused) as exc:
        w.MirrorKeys.parse(text)
    assert exc.value.code == "mirror_keys_invalid"
    _assert_no_secret(str(exc.value))


def test_mirror_keys_keep_old_ids_readable():
    keys = w.MirrorKeys.parse(
        f"active=k2;k1={_b64(32, 1)};k2={_b64(32, 3)};addressing={_b64(40, 2)}"
    )
    assert keys.active_key_id() == "k2"
    assert keys.encryption_key("k1") == bytes([1]) * 32
    assert len(keys.addressing_key()) == 40
    assert "k1" not in repr(keys) or _b64(32, 1) not in repr(keys)
    _assert_no_secret(repr(keys))


# --- DB connector -------------------------------------------------------------
def test_db_connector_refuses_every_other_database(tmp_path):
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    connect = w.db_connector(cfg, DB_PASSWORD_CANARY)
    for name in ("openbb_fmp_cache_test", "openbb_fmp_cache", "mysql", ""):
        with pytest.raises(w.WorkerRefused) as exc:
            connect(name)
        assert exc.value.code == "db_target"


def test_db_connector_is_lazy_and_uses_only_its_own_settings(tmp_path, monkeypatch):
    calls = []

    class FakePyMySQL:
        @staticmethod
        def connect(**kw):
            calls.append(kw)
            return object()

    monkeypatch.setitem(__import__("sys").modules, "pymysql", FakePyMySQL)
    cfg = w.WorkerConfig.from_env(_env(tmp_path, PDP_SYNC_DB_PORT="3307"))
    connect = w.db_connector(cfg, DB_PASSWORD_CANARY)
    assert calls == []
    connect("openbb_snaptrade_cache")
    assert calls[0]["host"] == "127.0.0.1" and calls[0]["port"] == 3307
    assert calls[0]["user"] == "pdp_sync_writer"
    assert calls[0]["password"] == DB_PASSWORD_CANARY
    assert calls[0]["database"] == "openbb_snaptrade_cache"
    assert calls[0]["autocommit"] is False
    assert calls[0]["ssl"]  # non-empty: PyMySQL treats {} as PREFERRED
    assert "ssl_disabled" not in calls[0]


def test_db_tls_verify_needs_the_mounted_ca(tmp_path, monkeypatch):
    calls = []

    class FakePyMySQL:
        @staticmethod
        def connect(**kw):
            calls.append(kw)
            return object()

    monkeypatch.setitem(__import__("sys").modules, "pymysql", FakePyMySQL)
    cfg = w.WorkerConfig.from_env(_env(tmp_path, PDP_SYNC_DB_TLS="verify"))
    with pytest.raises(w.WorkerRefused) as exc:
        w.db_connector(cfg, DB_PASSWORD_CANARY)
    assert exc.value.code == "db_tls_ca_missing"
    folder = _write_secrets(tmp_path)
    (folder / "snaptrade_sync_db_ca").write_text("PEM", encoding="utf-8")
    w.db_connector(cfg, DB_PASSWORD_CANARY)("openbb_portfolio")
    assert calls[0]["ssl"]["ca"] == str(folder / "snaptrade_sync_db_ca")
    assert calls[0]["ssl"]["check_hostname"] is True


def test_db_tls_disabled_is_explicit_only(tmp_path, monkeypatch):
    calls = []

    class FakePyMySQL:
        @staticmethod
        def connect(**kw):
            calls.append(kw)
            return object()

    monkeypatch.setitem(__import__("sys").modules, "pymysql", FakePyMySQL)
    cfg = w.WorkerConfig.from_env(_env(tmp_path, PDP_SYNC_DB_TLS="disabled"))
    w.db_connector(cfg, DB_PASSWORD_CANARY)("openbb_portfolio")
    assert calls[0]["ssl_disabled"] is True and "ssl" not in calls[0]
    with pytest.raises(w.WorkerRefused):
        w.WorkerConfig.from_env(_env(tmp_path, PDP_SYNC_DB_TLS="off"))


@pytest.mark.parametrize("host", ["10.0.0.9", "db.example", "192.0.2.1"])
def test_db_tls_disabled_is_refused_for_a_non_loopback_host(tmp_path, host):
    cfg = w.WorkerConfig.from_env(
        _env(tmp_path, PDP_SYNC_DB_TLS="disabled", PDP_SYNC_DB_HOST=host)
    )
    with pytest.raises(w.WorkerRefused) as exc:
        w.db_connector(cfg, DB_PASSWORD_CANARY)
    assert exc.value.code == "db_tls_disabled_non_loopback"


def _real_pymysql_connection(tmp_path, mode):
    """Build a real (deferred, never connected) PyMySQL Connection."""
    pymysql = pytest.importorskip("pymysql")
    certifi = pytest.importorskip("certifi")
    folder = _write_secrets(tmp_path)
    (folder / "snaptrade_sync_db_ca").write_bytes(Path(certifi.where()).read_bytes())
    cfg = w.WorkerConfig.from_env(_env(tmp_path, PDP_SYNC_DB_TLS=mode))
    captured = {}

    class Capture:
        @staticmethod
        def connect(**kw):
            captured.update(kw)

    import sys  # pylint: disable=import-outside-toplevel

    real = sys.modules["pymysql"]
    sys.modules["pymysql"] = Capture
    try:
        w.db_connector(cfg, DB_PASSWORD_CANARY)("openbb_portfolio")
    finally:
        sys.modules["pymysql"] = real
    # defer_connect: the object is configured but never opens a socket (the
    # FS-006 harness blocks sockets anyway). The fmp_cached test guard wraps
    # __init__ to refuse real databases; call the original initialiser.
    cls = pymysql.connections.Connection
    init = getattr(cls.__init__, "_fmp_guard_original", cls.__init__)
    conn = cls.__new__(cls)
    init(conn, **captured, defer_connect=True)
    return conn


@pytest.mark.parametrize("mode", ["required", "verify"])
def test_tls_modes_make_pymysql_require_tls(tmp_path, mode):
    conn = _real_pymysql_connection(tmp_path, mode)
    assert conn.ssl is True
    assert conn._ssl_required is True  # no plaintext fallback (not PREFERRED)
    if mode == "verify":
        assert conn.ctx.verify_mode == __import__("ssl").CERT_REQUIRED
        assert conn.ctx.check_hostname is True


def test_tls_disabled_on_loopback_is_plain(tmp_path):
    conn = _real_pymysql_connection(tmp_path, "disabled")
    assert conn.ssl is False and conn._ssl_required is False


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if sql == "SELECT DATABASE()":
            self._rows = [(self.conn.database,)]
        else:
            self._rows = [("remote-1",), ("remote-2",)]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    def __init__(self, database):
        self.database = database
        self.executed = []
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def close(self):
        self.closed = True


def test_account_scope_reads_included_open_links_only():
    conns = []

    def connect(db):
        conns.append(_Conn(db))
        return conns[-1]

    scope = w.MySqlAccountScope(connect)
    assert scope.included_remote_accounts(OWNER, BINDING) == {"remote-1", "remote-2"}
    sql, params = conns[0].executed[1]
    assert conns[0].database == "openbb_portfolio" and conns[0].closed
    assert params == (OWNER, BINDING)
    for needle in (
        "link_state = 'included'",
        "effective_to IS NULL",
        "account_id IS NOT NULL",
        "source_kind = 'snaptrade'",
    ):
        assert needle in sql


def test_account_scope_refuses_a_wrong_database():
    def connect(db):  # noqa: ARG001
        return _Conn("openbb_fmp_cache_test")

    with pytest.raises(w.WorkerRefused) as exc:
        w.MySqlAccountScope(connect).included_remote_accounts(OWNER, BINDING)
    assert exc.value.code == "db_target"


def test_build_service_wires_verified_tls_and_does_not_connect(tmp_path):
    _write_secrets(tmp_path)
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    secrets = w.load_secrets(cfg)
    opened = []
    service = w.build_service(cfg, secrets, connect=opened.append)
    assert opened == []
    transport = service.reader._client._transport  # noqa: SLF001
    assert isinstance(transport, UrllibTransport)
    assert transport._ssl_context.check_hostname  # noqa: SLF001
    assert service.control.queue is not None
    _assert_no_secret(repr(service))


# --- schedule -----------------------------------------------------------------
def test_next_run_is_today_before_the_hour_and_tomorrow_after():
    tz = "America/New_York"
    before = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)  # 06:00 EST
    after = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)  # 08:00 EST
    assert w.next_run_at(before, time(7, 0), tz) == datetime(
        2026, 12, 17, 12, 0, tzinfo=timezone.utc
    )
    assert w.next_run_at(after, time(7, 0), tz) == datetime(
        2026, 12, 18, 12, 0, tzinfo=timezone.utc
    )


def test_next_run_follows_daylight_saving():
    summer = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)  # 06:00 EDT
    assert w.next_run_at(summer, time(7, 0), "America/New_York") == datetime(
        2026, 7, 1, 11, 0, tzinfo=timezone.utc
    )


def test_next_run_is_strictly_in_the_future():
    at = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)  # exactly 07:00 EST
    assert w.next_run_at(at, time(7, 0), "America/New_York") > at


# --- worker run: kill switch, single flight, health ------------------------------
def _control(
    state: str = "ready", revoked: bool = False, ref: str = CRED_REF
) -> ConnectorControl:
    repo = InMemoryControlRepository()
    repo.add_binding(Binding(BINDING, OWNER, "snaptrade", state), ref)
    repo.record_consent(
        ConsentRecord(
            id=CONSENT,
            owner_id=OWNER,
            provider="snaptrade",
            policy_version="v1",
            approved_resources=("accounts", "balances", "positions", "transactions"),
            approved_at=NOW - timedelta(days=1),
            revoked_at=NOW if revoked else None,
        )
    )
    return ConnectorControl(repo, w.ScheduleQueue(), clock=lambda: NOW)


class FakeSync:
    def __init__(self, outcome="complete", reason=None, error=None):
        self.jobs = []
        self.outcome, self.reason, self.error = outcome, reason, error

    def __call__(self, job, *, window=None, watchdog=None):
        del window, watchdog  # FS-036 scheduling: see test_scheduler.py
        self.jobs.append(job)
        if self.error:
            raise self.error
        return SyncReport(
            job.job_id,
            "run-1",
            self.outcome,
            self.reason,
            {"pages": 3, "accounts_in_scope": 2},
        )


def _worker(tmp_path, control=None, sync=None, lock=None):
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    health = w.HealthFile(cfg.state_dir / "health.json", clock=lambda: NOW)
    return w.ConnectorWorker(
        cfg,
        control=control or _control(),
        sync=sync or FakeSync(),
        health=health,
        lock=lock or w.SingleFlight(cfg.state_dir / "worker.lock"),
        clock=lambda: NOW,
    )


def test_run_once_queues_a_schedule_job_and_records_health(tmp_path):
    sync = FakeSync()
    outcome = _worker(tmp_path, sync=sync).run_once("incremental")
    assert outcome == "complete"
    (job,) = sync.jobs
    assert job.requested_by == "schedule" and job.owner_id == OWNER
    assert job.resources == ("accounts", "balances", "positions", "transactions")
    health = _health(tmp_path)
    assert health["state"] == "idle" and health["last_outcome"] == "complete"
    assert health["last_success_at"] == NOW.isoformat()
    assert health["counters"] == {"pages": 3, "accounts_in_scope": 2}


@pytest.mark.parametrize(
    ("control", "reason"),
    [
        (lambda: _control("paused"), "paused"),
        (lambda: _control("disconnected"), "disconnected"),
        (lambda: _control(revoked=True), "consent_required"),
    ],
)
def test_kill_switch_blocks_before_any_fetch(tmp_path, control, reason):
    sync = FakeSync()
    assert _worker(tmp_path, control=control(), sync=sync).run_once() == "blocked"
    assert sync.jobs == []
    health = _health(tmp_path)
    assert health["state"] == "blocked" and health["reason"] == reason
    assert health["last_success_at"] is None


def test_unconfigured_owner_is_blocked(tmp_path):
    control = ConnectorControl(InMemoryControlRepository(), w.ScheduleQueue())
    sync = FakeSync()
    assert _worker(tmp_path, control=control, sync=sync).run_once() == "blocked"
    assert sync.jobs == [] and _health(tmp_path)["reason"] == "unconfigured"


def test_control_store_failure_is_a_safe_failed_run(tmp_path):
    class Broken:
        def request_sync(self, *a, **k):
            raise ConnectionError(f"host 10.0.0.4 password {DB_PASSWORD_CANARY}")

    sync = FakeSync()
    assert _worker(tmp_path, control=Broken(), sync=sync).run_once() == "failed"
    assert sync.jobs == []
    text = (tmp_path / "state" / "health.json").read_text("utf-8")
    assert _health(tmp_path)["reason"] == "control_unavailable"
    _assert_no_secret(text)
    assert "10.0.0.4" not in text


def test_sync_crash_is_recorded_by_class_only(tmp_path, caplog):
    sync = FakeSync(error=RuntimeError(f"boom {CANARY_CONSUMER_KEY}"))
    caplog.set_level(logging.DEBUG)
    assert _worker(tmp_path, sync=sync).run_once() == "failed"
    health = _health(tmp_path)
    assert health["reason"] == "internal_error" and health["state"] == "idle"
    _assert_no_secret(caplog.text + json.dumps(health))


def test_single_flight_skips_while_another_run_holds_the_lock(tmp_path):
    cfg = w.WorkerConfig.from_env(_env(tmp_path))
    holder = w.SingleFlight(cfg.state_dir / "worker.lock")
    assert holder.acquire()
    try:
        sync = FakeSync()
        outcome = _worker(
            tmp_path, sync=sync, lock=w.SingleFlight(cfg.state_dir / "worker.lock")
        ).run_once()
        assert outcome == "in_flight" and sync.jobs == []
    finally:
        holder.release()
    sync = FakeSync()
    assert _worker(tmp_path, sync=sync).run_once() == "complete"


def test_health_file_is_an_allowlist_of_codes_and_counts(tmp_path):
    sync = FakeSync(outcome="incomplete", reason="incomplete")
    _worker(tmp_path, sync=sync).run_once()
    health = _health(tmp_path)
    assert set(health) <= w.HEALTH_FIELDS
    assert all(isinstance(v, int) for v in health["counters"].values())
    if os.name == "posix":
        mode = (tmp_path / "state" / "health.json").stat().st_mode & 0o777
        assert mode == 0o600


# --- main: exit status and health --------------------------------------------
def test_main_disabled_exits_zero_without_reading_secrets(tmp_path):
    env = _env(tmp_path, SNAPTRADE_WORKER_ENABLED="false")
    assert w.main(["run"], env=env) == w.EXIT_OK
    assert _health(tmp_path)["state"] == "disabled"


def test_main_missing_key_exits_config_safely(tmp_path, capsys):
    _write_secrets(tmp_path, snaptrade_consumer_key=None)
    rc = w.main(["run"], env=_env(tmp_path))
    assert rc == w.EXIT_CONFIG
    health = _health(tmp_path)
    assert health["state"] == "refused" and health["reason"] == "secret_missing"
    out = capsys.readouterr()
    _assert_no_secret(out.out + out.err)


def test_main_refuses_secret_in_env_before_anything_else(tmp_path):
    _write_secrets(tmp_path)
    env = _env(tmp_path, SNAPTRADE_CONSUMER_KEY=CANARY_CONSUMER_KEY)
    assert w.main(["check"], env=env) == w.EXIT_CONFIG
    assert _health(tmp_path)["reason"] == "secret_in_env"


def test_main_check_validates_without_network_or_db(tmp_path):
    _write_secrets(tmp_path)
    assert w.main(["check"], env=_env(tmp_path)) == w.EXIT_OK


def test_health_command(tmp_path):
    env = _env(tmp_path)
    assert w.main(["health"], env=env) == w.EXIT_FAILED  # no file yet
    hf = w.HealthFile(tmp_path / "state" / "health.json")
    hf.write(state="idle")
    assert w.main(["health"], env=env) == w.EXIT_OK
    hf.write(state="refused", reason="secret_missing")
    assert w.main(["health"], env=env) == w.EXIT_FAILED


def test_health_command_fails_after_a_failed_run(tmp_path):
    env = _env(tmp_path)
    hf = w.HealthFile(tmp_path / "state" / "health.json")
    hf.write(state="idle", last_outcome="failed", reason="control_unavailable")
    assert w.main(["health"], env=env) == w.EXIT_FAILED
    hf.write(state="idle", last_outcome="blocked", reason="paused")
    assert w.main(["health"], env=env) == w.EXIT_OK


def test_health_command_flags_a_stale_heartbeat(tmp_path):
    old = datetime.now(timezone.utc) - timedelta(hours=3)
    hf = w.HealthFile(tmp_path / "state" / "health.json", clock=lambda: old)
    hf.write(state="idle")
    assert w.main(["health"], env=_env(tmp_path)) == w.EXIT_FAILED


def test_serve_stops_on_request_without_running(tmp_path):
    worker = _worker(tmp_path)
    stop = w.threading.Event()
    stop.set()
    worker.serve(stop)
    assert _health(tmp_path)["state"] == "stopped"


def test_serve_runs_when_the_schedule_is_due(tmp_path):
    sync = FakeSync()
    worker = _worker(tmp_path, sync=sync)
    stop = w.threading.Event()
    waits = []

    def fake_wait(seconds):
        waits.append(seconds)
        if len(waits) > 1:
            stop.set()
        return stop.is_set()

    worker._clock = lambda: NOW  # 07:00 EST: next run is tomorrow
    worker._next_run = lambda now: now  # due immediately
    worker.serve(stop, wait=fake_wait)
    assert len(sync.jobs) >= 1


def test_owner_id_is_kept_verbatim(tmp_path):
    upper = OWNER.upper()
    cfg = w.WorkerConfig.from_env(_env(tmp_path, SNAPTRADE_WORKER_OWNER_ID=upper))
    assert cfg.owner_id == upper  # owner_id is ascii_bin (case-sensitive)


# --- FS-038 #1579: the configured credential must be the binding's -------------
@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("locked:snaptrade-key-1", "credential_locked"),
        ("snaptrade-key-2", "credential_mismatch"),
    ],
)
def test_worker_refuses_a_locked_or_rotated_credential(tmp_path, ref, reason):
    sync = FakeSync()
    worker = _worker(tmp_path, control=_control(ref=ref), sync=sync)
    assert worker.run_once() == "blocked"
    assert sync.jobs == []  # nothing fetched with a key the binding disowns
    health = json.loads((tmp_path / "state" / "health.json").read_text())
    assert health["reason"] == reason


def test_worker_runs_when_the_credential_matches(tmp_path):
    sync = FakeSync()
    assert _worker(tmp_path, sync=sync).run_once() == "complete"
    assert sync.jobs  # the scheduler (#1577) may run several resource jobs


@pytest.mark.parametrize("bad", ["", "locked:x", "a b", "x" * 65])
def test_credential_ref_is_required_and_validated(tmp_path, bad):
    with pytest.raises(w.WorkerRefused):
        w.WorkerConfig.from_env(_env(tmp_path, SNAPTRADE_WORKER_CREDENTIAL_REF=bad))


# --- FS-039 #1580: erasure tombstones and the backup-restore fence ---------------
def _tombstone(tid: str, binding: str, key_name: str):
    from portfolio_utils.portfolio_db import erasure_ledger as el  # noqa: PLC0415
    from portfolio_utils.portfolio_db.connector_control import (  # noqa: PLC0415
        Tombstone,
    )

    return Tombstone(
        id=tid,
        owner_id=OWNER,
        provider="snaptrade",
        binding_id=binding,
        secret_ref_sha256=el.secret_ref_digest(key_name),
        preview_sha256="c" * 64,
        erased_at=datetime(2026, 12, 17, tzinfo=timezone.utc),
    )


def _ledger():
    from portfolio_utils.portfolio_db import erasure_ledger as el  # noqa: PLC0415

    return el.ledger_from_env()


def _health(tmp_path) -> dict:
    return json.loads((tmp_path / "state" / "health.json").read_text())


def test_restored_backup_fences_the_worker_until_tombstones_are_reapplied(tmp_path):
    """PRD 21: a restored DB lacks the tombstone; the worker fetches nothing."""
    _ledger().append(_tombstone("t-1", "old-binding", "old-key"))
    control = _control()  # restored: ready binding, active consent
    sync = FakeSync()
    worker = _worker(tmp_path, control=control, sync=sync)
    assert worker.run_once() == "blocked"
    assert sync.jobs == [] and _health(tmp_path)["reason"] == "restore_fence_closed"
    control.repo.erasures.append(_tombstone("t-1", "old-binding", "old-key"))
    assert _worker(tmp_path, control=control, sync=sync).run_once() == "complete"


@pytest.mark.parametrize(
    ("binding", "key_name", "reason"),
    [
        (BINDING, "some-other-key", "connector_erased"),
        ("another-binding", CRED_REF, "credential_erased"),
    ],
)
def test_a_restored_secret_or_binding_never_resurrects_access(
    tmp_path, binding, key_name, reason
):
    """Erased binding id or erased credential name: refused even when 'ready'."""
    tomb = _tombstone("t-1", binding, key_name)
    _ledger().append(tomb)
    control = _control()
    control.repo.erasures.append(tomb)  # tombstones applied, fence open
    sync = FakeSync()
    assert _worker(tmp_path, control=control, sync=sync).run_once() == "blocked"
    assert sync.jobs == [] and _health(tmp_path)["reason"] == reason


def test_a_damaged_ledger_blocks_the_worker(tmp_path):
    path = Path(os.environ["PDP_ERASURE_LEDGER"])
    path.write_text(path.read_text() + "{broken\n")
    sync = FakeSync()
    assert _worker(tmp_path, sync=sync).run_once() == "blocked"
    assert sync.jobs == [] and _health(tmp_path)["reason"] == "ledger_corrupt"


@pytest.mark.parametrize("bad", ["", "relative/ledger"])
def test_erasure_ledger_is_required_and_absolute(tmp_path, bad):
    with pytest.raises(w.WorkerRefused):
        w.WorkerConfig.from_env(_env(tmp_path, PDP_ERASURE_LEDGER=bad))

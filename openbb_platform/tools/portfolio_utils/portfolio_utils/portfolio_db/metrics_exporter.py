"""SnapTrade connector metrics exporter with an enforced label allowlist (#1647).

Runbook G-4, NFR-004, NFR-008. Usage
(``python -m portfolio_utils.portfolio_db.metrics_exporter``)::

    metrics_exporter [--health-file PATH] [--control] --once
    metrics_exporter [--health-file PATH] [--host 127.0.0.1] [--port 9647]

``--once`` prints one Prometheus text exposition to stdout (for a textfile
collector or a manual check). Without it the exporter serves ``GET /metrics``
on a loopback address. ``--control`` is refused in serve mode
(``control_requires_once``): it holds owner-control database credentials and
takes share locks on every read, so a long-lived scrape target must not carry
it. Run ``--control --once`` on a timer instead; a read-only reader role is
#1666.

Rules this module enforces (runbook section 7):

* **Sources.** Only the existing operational surfaces: the worker health file
  (``<SNAPTRADE_WORKER_STATE_DIR>/health.json``, read-only, known fields only)
  and, with ``--control``, :meth:`.connector_control.ConnectorControl.status`
  (the same call the wizard status route and ``connector_cli status`` make: it
  reads the binding, consent and policy epoch, never a fact table). It never
  writes, never enqueues and never imports the SnapTrade adapter, so it cannot
  make a SnapTrade or brokerage call. ``queued_jobs`` and the last
  retrieval/publication timestamps of the status are not exported: like the
  CLI, the status call has no job queue and would always report ``0``/``null``.
* **Labels.** Every sample goes through :class:`MetricSet`. A label key that
  is not in :data:`LABEL_ALLOWLIST`, or not declared for the metric, is refused
  (:class:`LabelRefused`). Every label value must be a member of the key's
  closed enum, and before that it is checked for shapes that look like an
  account id, a symbol, an amount, an email, an id or a path, which are
  refused even if an enum were loosened. Collectors map unknown codes to
  ``other`` so a new code upstream never reaches a label as free text.
  Refusal messages name the label key and the rule, never the value.
* **Loopback only.** :func:`check_loopback` accepts ``localhost`` (bound as
  ``127.0.0.1``) and literal loopback addresses (``127.0.0.0/8``, ``::1``)
  only; anything else, including other host names, is refused before a socket
  is opened, and the bound address is checked again after binding.
* **Bounded serving.** The server is single-threaded (one request at a time,
  so at most one collection and one control read run at once; a lock also
  serializes collection), every request has a whole-request deadline
  (:data:`REQUEST_TIMEOUT_SECONDS`), ``SO_REUSEADDR`` is off and a request
  error is logged by exception class only.

Exit codes: 0 ok, 2 refused (bad bind address or settings), 1 failure.
"""

# CLI: prints are its output (metrics, refusal codes; never values or secrets).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import io
import ipaddress
import json
import logging
import math
import os
import re
import socket
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .freshness import STATES as FRESHNESS_VOCABULARY

LOG = logging.getLogger("portfolio_utils.portfolio_db.metrics_exporter")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9647
DEFAULT_STATE_DIR = "/run/snaptrade-worker"  # same default as the worker
STATE_DIR_ENV = "SNAPTRADE_WORKER_STATE_DIR"
OWNER_ID_ENV = "IMPORT_WIZARD_OWNER_ID"  # the CLI's and the wizard's owner
HEALTH_FILE_NAME = "health.json"
MAX_HEALTH_BYTES = 64 * 1024
MAX_INT_VALUE = 2**53  # largest integer a float (and Prometheus) holds exactly
REQUEST_TIMEOUT_SECONDS = 5.0
OTHER = "other"

# -- closed enums (one per label key) -----------------------------------------

SOURCES = frozenset({"health_file", "control_status"})
PROVIDERS = frozenset({"snaptrade"})
WORKER_STATES = frozenset(
    {"running", "idle", "blocked", "stopped", "disabled", "refused", OTHER}
)
OUTCOMES = frozenset(
    {
        "complete",
        "incomplete",
        "paused",
        "cancelled",
        "blocked",
        "in_flight",
        "failed",
        "stuck",
        OTHER,
    }
)
# The shared freshness vocabulary (#1691); no local copy.
FRESHNESS_STATES = frozenset({*FRESHNESS_VOCABULARY, OTHER})
WINDOWS = frozenset({"auto", "incremental", "reconcile_90", "full", OTHER})
# The worker's run counters (``snaptrade.sync._Run.counters``).
COUNTERS = frozenset(
    {
        "accounts_in_scope",
        "accounts_unmapped",
        "accounts_missing",
        "resources_complete",
        "resources_incomplete",
        "no_change",
        "connection_disabled",
        "pages",
    }
)
CONNECTION_STATES = frozenset(
    {
        "unconfigured",
        "ready",
        "consent_required",
        "verifying",
        "mapping_required",
        "paused",
        "disconnected",
        "disabled",
        "reconnect_required",
        OTHER,
    }
)
# Reason classes written by the gate, the worker, the shadow sync and the
# adapter's error categories. Anything else is exported as ``other``.
REASON_CODES = frozenset(
    {
        # connector_control gate
        "unsupported_provider",
        "unconfigured",
        "wrong_owner",
        "paused",
        "disconnected",
        "disabled",
        "reconnect_required",
        "consent_required",
        "consent_invalid",
        "consent_expired",
        # worker
        "not_enabled",
        "config",
        "db_target",
        "db_tls_ca_missing",
        "db_tls_disabled_non_loopback",
        "mirror_keys_invalid",
        "secret_in_env",
        "secret_invalid",
        "secret_missing",
        "secret_permissions",
        "tls_override",
        "control_refused",
        "control_unavailable",
        "credential_locked",
        "credential_mismatch",
        "credential_erased",
        "connector_erased",
        "restore_fence_closed",
        "internal_error",
        "stuck",
        "stuck_run",
        "state_not_persisted",
        # shadow sync
        "blocked",
        "in_flight",
        "storage_threshold",
        "mirror_unavailable",
        "run_state",
        "commit_vetoed",
        "connection_disabled",
        "policy_epoch_changed",
        # adapter error categories
        "adapter",
        "denied",
        "not_allowlisted",
        "trade_denied",
        "billable_denied",
        "capability_disabled",
        "invalid_parameter",
        "transport",
        "redirect_refused",
        "decode",
        "auth",
        "forbidden",
        "not_found",
        "rate_limited",
        "upstream",
        "bad_request",
        "cost_guard_denied",
        "rate_limited_local",
        "retry_exhausted",
        OTHER,
    }
)

#: The documented label allowlist (runbook section 7): label key -> closed enum.
LABEL_ALLOWLIST: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "source": SOURCES,
        "provider": PROVIDERS,
        "state": WORKER_STATES,
        "outcome": OUTCOMES,
        "freshness": FRESHNESS_STATES,
        "window": WINDOWS,
        "counter": COUNTERS,
        "connection_state": CONNECTION_STATES,
        "reason": REASON_CODES,
        "blocked_reason": REASON_CODES,
    }
)

# -- value shapes refused for every label, whatever its enum says ---------------

_VALUE_SHAPE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_SENSITIVE_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"@")),
    ("amount", re.compile(r"[$€£¥]|\d[.,]\d|^[-+]?\d")),
    ("account_id", re.compile(r"\d{4,}")),
    ("symbol", re.compile(r"[A-Z]")),
    ("hex_id", re.compile(r"[0-9a-fA-F]{8,}|[0-9a-fA-F]{4,}-[0-9a-fA-F]{4,}")),
    ("path_or_url", re.compile(r"[/\\:]")),
    ("whitespace", re.compile(r"\s")),
)
_METRIC_NAME = re.compile(r"^snaptrade_[a-z0-9_]{1,80}$")


class LabelRefused(ValueError):
    """A label key or value refused by the allowlist.

    ``code`` is one of ``label_key_not_allowed``, ``label_keys_mismatch``,
    ``label_value_sensitive`` or ``label_value_not_allowed``; the message names
    the key and the rule only, never the refused value.
    """

    def __init__(self, code: str, key: str, rule: str = "") -> None:
        super().__init__(f"{code}: label {key!r}" + (f" ({rule})" if rule else ""))
        self.code = code
        self.key = key
        self.rule = rule


class ExporterRefused(Exception):
    """A refused start (bind address, settings); ``code`` is printable."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_label(key: str, value: Any) -> str:
    """Return ``value`` if ``key`` is allowlisted and the value is allowed."""
    allowed = LABEL_ALLOWLIST.get(key)
    if allowed is None:
        raise LabelRefused("label_key_not_allowed", str(key)[:40])
    text = str(value)
    for rule, pattern in _SENSITIVE_SHAPES:
        if pattern.search(text):
            raise LabelRefused("label_value_sensitive", key, rule)
    if not _VALUE_SHAPE.fullmatch(text):
        raise LabelRefused("label_value_sensitive", key, "not_a_code")
    if text not in allowed:
        raise LabelRefused("label_value_not_allowed", key, "not_in_enum")
    return text


def enum_or_other(value: Any, allowed: frozenset[str]) -> str:
    """Map a code to itself when it is in ``allowed``, else to ``other``."""
    text = value if isinstance(value, str) else None
    return text if text in allowed else OTHER


@dataclass(frozen=True)
class MetricSpec:
    """One exported metric: name, type, help text and its label keys."""

    name: str
    kind: str  # gauge
    help: str
    labels: tuple[str, ...] = ()


_SPECS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "snaptrade_exporter_source_up",
        "gauge",
        "1 when the source was read, 0 when it was missing or unreadable.",
        ("source",),
    ),
    MetricSpec(
        "snaptrade_worker_state",
        "gauge",
        "Worker state from the health file (one-hot).",
        ("state",),
    ),
    MetricSpec(
        "snaptrade_worker_reason",
        "gauge",
        "Reason class of the worker state (1 when set).",
        ("reason",),
    ),
    MetricSpec(
        "snaptrade_worker_last_outcome",
        "gauge",
        "Outcome of the last run (1 when known).",
        ("outcome",),
    ),
    MetricSpec(
        "snaptrade_worker_freshness",
        "gauge",
        "Freshness state of the last successful run (one-hot).",
        ("freshness",),
    ),
    MetricSpec(
        "snaptrade_worker_window",
        "gauge",
        "Activity window of the current or last run (1 when known).",
        ("window",),
    ),
    MetricSpec(
        "snaptrade_worker_run_counter",
        "gauge",
        "Operational counters of the last run.",
        ("counter",),
    ),
    MetricSpec(
        "snaptrade_worker_failures",
        "gauge",
        "Consecutive failed runs (retry/backoff state).",
    ),
    MetricSpec(
        "snaptrade_worker_known_gaps",
        "gauge",
        "Full-reconcile chunks recorded as known gaps.",
    ),
    MetricSpec(
        "snaptrade_worker_state_persisted",
        "gauge",
        "1 when the schedule state was persisted, 0 when it was not.",
    ),
    MetricSpec(
        "snaptrade_worker_health_age_seconds",
        "gauge",
        "Seconds since the worker last wrote its health file.",
    ),
    MetricSpec(
        "snaptrade_worker_last_run_age_seconds",
        "gauge",
        "Seconds since the last run started.",
    ),
    MetricSpec(
        "snaptrade_worker_last_success_age_seconds",
        "gauge",
        "Seconds since the last successful run.",
    ),
    MetricSpec(
        "snaptrade_worker_last_status_age_seconds",
        "gauge",
        "Seconds since the last connection status poll.",
    ),
    MetricSpec(
        "snaptrade_worker_next_run_in_seconds",
        "gauge",
        "Seconds until the next scheduled run (negative when overdue).",
    ),
    MetricSpec(
        "snaptrade_worker_retry_in_seconds",
        "gauge",
        "Seconds until the next retry (negative when overdue).",
    ),
    MetricSpec(
        "snaptrade_connector_configured",
        "gauge",
        "1 when the owner has a connector binding.",
        ("provider",),
    ),
    MetricSpec(
        "snaptrade_connector_connection_state",
        "gauge",
        "Connection state of the binding (one-hot).",
        ("provider", "connection_state"),
    ),
    MetricSpec(
        "snaptrade_connector_blocked",
        "gauge",
        "1 when the consent/policy gate refuses new sync jobs.",
        ("provider",),
    ),
    MetricSpec(
        "snaptrade_connector_blocked_reason",
        "gauge",
        "Blocked-reason class of the gate (1 when blocked).",
        ("provider", "blocked_reason"),
    ),
    MetricSpec(
        "snaptrade_connector_policy_epoch",
        "gauge",
        "Current policy epoch number.",
        ("provider",),
    ),
)
METRICS: Mapping[str, MetricSpec] = MappingProxyType({s.name: s for s in _SPECS})


def _format_number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) <= MAX_INT_VALUE:
        return str(int(value))
    return repr(float(value))


class MetricSet:
    """Samples whose names and labels are checked against the allowlist."""

    def __init__(self) -> None:
        """Start empty."""
        self._samples: dict[str, list[tuple[tuple[tuple[str, str], ...], float]]] = {}

    def add(self, name: str, value: float | int | bool, **labels: Any) -> None:
        """Add one sample; refuse an unknown metric, label key or value."""
        spec = METRICS.get(name)
        if spec is None or not _METRIC_NAME.fullmatch(name):
            raise ValueError("unknown metric")
        for key in labels:
            if key not in LABEL_ALLOWLIST:
                raise LabelRefused("label_key_not_allowed", str(key)[:40])
        if set(labels) != set(spec.labels):
            raise LabelRefused("label_keys_mismatch", name)
        checked = tuple((k, check_label(k, labels[k])) for k in spec.labels)
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, (int, float)):
            raise ValueError("metric value must be a number")
        self._samples.setdefault(name, []).append((checked, float(value)))

    def one_hot(self, name: str, key: str, current: str, **fixed: Any) -> None:
        """Add ``1`` for ``current`` and ``0`` for every other enum member."""
        for member in sorted(LABEL_ALLOWLIST[key]):
            self.add(name, int(member == current), **fixed, **{key: member})

    def label_pairs(self) -> Iterable[tuple[str, str]]:
        """Yield every ``(key, value)`` label pair in the set (tests, audits)."""
        for rows in self._samples.values():
            for labels, _ in rows:
                yield from labels

    def render(self) -> str:
        """Return the Prometheus text exposition format (0.0.4)."""
        lines: list[str] = []
        for spec in _SPECS:
            rows = self._samples.get(spec.name)
            if not rows:
                continue
            lines.append(f"# HELP {spec.name} {spec.help}")
            lines.append(f"# TYPE {spec.name} {spec.kind}")
            for labels, value in rows:
                body = ",".join(f'{k}="{v}"' for k, v in labels)
                head = f"{spec.name}{{{body}}}" if body else spec.name
                lines.append(f"{head} {_format_number(value)}")
        return "\n".join(lines) + "\n"


# -- sources ---------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _int_field(value: Any) -> int | None:
    """Return ``value`` clamped to ``0..2**53``, or ``None`` if not a usable number.

    A non-finite float, or an integer too large to become a float, is treated
    as absent so one bad field never fails the whole scrape.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    return int(min(max(number, 0.0), float(MAX_INT_VALUE)))


_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)  # POSIX: refuse a symlink as the last component
    | getattr(os, "O_NONBLOCK", 0)  # POSIX: never block on a FIFO
    | getattr(os, "O_BINARY", 0)  # Windows: no newline translation
)


def _read_regular_file(path: Path, limit: int) -> bytes | None:
    """Return up to ``limit`` bytes of a regular file, or ``None``.

    Opened with ``O_NOFOLLOW``/``O_NONBLOCK`` where the platform has them
    (Windows has neither) and checked with ``fstat`` on the open descriptor,
    so a symlink, FIFO, device or directory is never read.
    """
    try:
        fd = os.open(os.fspath(path), _OPEN_FLAGS)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        size = 0
        while size < limit:
            chunk = os.read(fd, limit - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_health(path: Path) -> dict[str, Any] | None:
    """Return the health file as a dict, or ``None`` if missing or unreadable."""
    raw = _read_regular_file(Path(path), MAX_HEALTH_BYTES + 1)
    if raw is None or len(raw) > MAX_HEALTH_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def collect_health(metrics: MetricSet, path: Path, now: datetime) -> None:
    """Export the worker health file's operational fields (allowlisted only)."""
    data = read_health(path)
    metrics.add("snaptrade_exporter_source_up", data is not None, source="health_file")
    if data is None:
        return
    metrics.one_hot(
        "snaptrade_worker_state",
        "state",
        enum_or_other(data.get("state"), WORKER_STATES),
    )
    if data.get("reason") is not None:
        metrics.add(
            "snaptrade_worker_reason",
            1,
            reason=enum_or_other(data.get("reason"), REASON_CODES),
        )
    if data.get("last_outcome") is not None:
        metrics.add(
            "snaptrade_worker_last_outcome",
            1,
            outcome=enum_or_other(data.get("last_outcome"), OUTCOMES),
        )
    if data.get("freshness") is not None:
        metrics.one_hot(
            "snaptrade_worker_freshness",
            "freshness",
            enum_or_other(data.get("freshness"), FRESHNESS_STATES),
        )
    if data.get("window") is not None:
        metrics.add(
            "snaptrade_worker_window",
            1,
            window=enum_or_other(data.get("window"), WINDOWS),
        )
    counters = data.get("counters")
    if isinstance(counters, dict):
        for name in sorted(COUNTERS):
            number = _int_field(counters.get(name))
            if number is not None:
                metrics.add("snaptrade_worker_run_counter", number, counter=name)
    for field, metric in (
        ("failures", "snaptrade_worker_failures"),
        ("known_gaps", "snaptrade_worker_known_gaps"),
    ):
        number = _int_field(data.get(field))
        if number is not None:
            metrics.add(metric, number)
    if isinstance(data.get("state_persisted"), bool):
        metrics.add("snaptrade_worker_state_persisted", data["state_persisted"])
    for field, metric in (
        ("updated_at", "snaptrade_worker_health_age_seconds"),
        ("last_run_at", "snaptrade_worker_last_run_age_seconds"),
        ("last_success_at", "snaptrade_worker_last_success_age_seconds"),
        ("last_status_at", "snaptrade_worker_last_status_age_seconds"),
    ):
        stamp = _parse_ts(data.get(field))
        if stamp is not None:
            metrics.add(metric, round((now - stamp).total_seconds(), 3))
    for field, metric in (
        ("next_run_at", "snaptrade_worker_next_run_in_seconds"),
        ("retry_at", "snaptrade_worker_retry_in_seconds"),
    ):
        stamp = _parse_ts(data.get(field))
        if stamp is not None:
            metrics.add(metric, round((stamp - now).total_seconds(), 3))


StatusReader = Callable[[], Mapping[str, Any]]


def collect_control(metrics: MetricSet, read_status: StatusReader | None) -> None:
    """Export the connector status allowlist (no queue, no facts)."""
    if read_status is None:
        return
    try:
        status = dict(read_status())
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        # class name only: database messages can carry values
        LOG.warning(
            "metrics exporter: control status unavailable (%s)", type(exc).__name__
        )
        metrics.add("snaptrade_exporter_source_up", 0, source="control_status")
        return
    metrics.add("snaptrade_exporter_source_up", 1, source="control_status")
    provider = enum_or_other(status.get("provider"), PROVIDERS)
    if provider == OTHER:
        return
    metrics.add(
        "snaptrade_connector_configured",
        bool(status.get("configured")),
        provider=provider,
    )
    metrics.one_hot(
        "snaptrade_connector_connection_state",
        "connection_state",
        enum_or_other(status.get("connection_state"), CONNECTION_STATES),
        provider=provider,
    )
    blocked = bool(status.get("blocked"))
    metrics.add("snaptrade_connector_blocked", blocked, provider=provider)
    if blocked and status.get("blocked_reason") is not None:
        metrics.add(
            "snaptrade_connector_blocked_reason",
            1,
            provider=provider,
            blocked_reason=enum_or_other(status.get("blocked_reason"), REASON_CODES),
        )
    epoch = _int_field(status.get("policy_epoch"))
    if epoch is not None:
        metrics.add("snaptrade_connector_policy_epoch", epoch, provider=provider)


def control_status_reader(
    owner_id: str,
    provider: str = "snaptrade",
    repo_factory: Callable[[], Any] | None = None,
) -> StatusReader:
    """Return a reader for :meth:`ConnectorControl.status` (binding, consent, epoch).

    The default repository is the ``openbb_portfolio`` control repository
    (``PDP_PORTFOLIO_DB_*``), as ``connector_cli status`` uses. A fresh
    repository is built per scrape and only ``status`` is called.
    """
    # pylint: disable=import-outside-toplevel
    from .connector_control import ConnectorControl, InMemoryJobQueue  # noqa: PLC0415

    def factory() -> Any:
        if repo_factory is not None:
            return repo_factory()
        from .connector_control_mysql import MySqlControlRepository  # noqa: PLC0415

        return MySqlControlRepository()

    def read() -> Mapping[str, Any]:
        return ConnectorControl(factory(), InMemoryJobQueue()).status(
            owner_id, provider
        )

    return read


def collect(
    health_path: Path | None,
    read_status: StatusReader | None = None,
    now: datetime | None = None,
) -> MetricSet:
    """Collect every enabled source into one checked :class:`MetricSet`."""
    metrics = MetricSet()
    moment = now or _utcnow()
    if health_path is not None:
        collect_health(metrics, health_path, moment)
    collect_control(metrics, read_status)
    return metrics


# -- loopback-only server -----------------------------------------------------------


def check_loopback(host: str) -> str:
    """Return the address to bind for ``host``; refuse anything not loopback."""
    text = (host or "").strip()
    if text.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        raise ExporterRefused("bind_not_loopback") from None
    if not address.is_loopback:
        raise ExporterRefused("bind_not_loopback")
    return str(address)


def check_port(port: int) -> int:
    """Return ``port`` if it is an unprivileged TCP port (1024-65535) or 0."""
    if port != 0 and not 1024 <= port <= 65535:
        raise ExporterRefused("port_invalid")
    return port


class _DeadlineReader(io.RawIOBase):
    """Socket reader that refuses to read past a whole-request deadline.

    A plain socket timeout restarts on every byte, so a client that trickles
    one byte at a time could hold the server indefinitely; each ``recv`` here
    only gets the time left until the deadline.
    """

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        """Wrap ``sock`` until ``deadline`` (``time.monotonic`` seconds)."""
        super().__init__()
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        """Return ``True``."""
        return True

    def readinto(self, buffer: Any) -> int:
        """Receive into ``buffer``; raise ``TimeoutError`` once the deadline passed."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(buffer)


class _Handler(BaseHTTPRequestHandler):
    server_version = "snaptrade-metrics"
    sys_version = ""
    collector: Callable[[], str]
    timeout = REQUEST_TIMEOUT_SECONDS  # socket timeout; also the request deadline

    def setup(self) -> None:
        """Read the request through a reader bound to one whole-request deadline."""
        super().setup()
        self.rfile.close()  # drop the makefile reference so the socket can close
        deadline = time.monotonic() + float(self.timeout or REQUEST_TIMEOUT_SECONDS)
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, deadline))

    def do_GET(self) -> None:  # noqa: N802
        """Serve ``/metrics``; every other path is 404."""
        if self.path.split("?", 1)[0] != "/metrics":
            self._send(404, "not found\n", "text/plain; charset=utf-8")
            return
        try:
            body = self.collector()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            LOG.warning("metrics exporter: collection failed (%s)", type(exc).__name__)
            self._send(500, "collection failed\n", "text/plain; charset=utf-8")
            return
        self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")

    def _send(self, code: int, body: str, content_type: str) -> None:
        data = body.encode("utf-8")
        self.connection.settimeout(self.timeout)  # writes get their own timeout
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Do not log request lines (paths and client addresses)."""
        del format, args


class LoopbackMetricsServer(HTTPServer):
    """A single-threaded ``HTTPServer`` that only ever listens on loopback.

    One request is handled at a time and each has a whole-request deadline
    (``timeout``, default :data:`REQUEST_TIMEOUT_SECONDS`), so idle or slow
    clients cannot pile up threads, and collection (with its control
    database read) never runs concurrently; a lock enforces that too, for
    any caller that drives the handler from several threads.
    """

    allow_reuse_address = False
    request_queue_size = 5

    def __init__(
        self,
        host: str,
        port: int,
        collector: Callable[[], str],
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Check the address, bind, then check the bound address again."""
        address = check_loopback(host)
        check_port(port)
        if ":" in address:
            self.address_family = socket.AF_INET6
        lock = threading.Lock()

        def serialized() -> str:
            with lock:
                return collector()

        handler = type(
            "MetricsHandler",
            (_Handler,),
            {"collector": staticmethod(serialized), "timeout": float(timeout)},
        )
        super().__init__((address, port), handler)
        bound = self.server_address[0]
        try:
            ok = ipaddress.ip_address(str(bound)).is_loopback
        except ValueError:
            ok = False
        if not ok:  # pragma: no cover - defence in depth
            self.server_close()
            raise ExporterRefused("bind_not_loopback")

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Log the exception class only: no client address, no traceback."""
        del request, client_address
        LOG.warning(
            "metrics exporter: request failed (%s)", type(sys.exc_info()[1]).__name__
        )


# -- CLI ----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.metrics_exporter",
        description=(
            "SnapTrade connector metrics (#1647). Reads the worker health file "
            "and, with --control, the connector status; labels are limited to "
            "the runbook allowlist. Loopback only."
        ),
    )
    p.add_argument(
        "--health-file",
        help=f"worker health file (default: ${STATE_DIR_ENV}/{HEALTH_FILE_NAME})",
    )
    p.add_argument(
        "--no-health",
        action="store_true",
        help="do not read the worker health file",
    )
    p.add_argument(
        "--control",
        action="store_true",
        help=f"also export the connector status (needs {OWNER_ID_ENV} and "
        "PDP_PORTFOLIO_DB_*); only with --once (run it on a timer)",
    )
    p.add_argument("--host", default=DEFAULT_HOST, help="loopback address only")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--once", action="store_true", help="print once and exit")
    return p


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    repo_factory: Callable[[], Any] | None = None,
    out: Callable[[str], None] = print,
    serve: bool = True,
) -> int:
    """Entry point: 0 ok, 2 refused, 1 failure.

    ``environ``, ``repo_factory`` and ``out`` are injectable for tests;
    ``serve=False`` builds and closes the server without serving.
    """
    args = _parser().parse_args(argv)
    env = os.environ if environ is None else environ
    try:
        if args.control and not args.once:
            # Owner-control credentials and FOR SHARE locks on every scrape are
            # not acceptable in a long-lived server; a reader role is #1666.
            raise ExporterRefused("control_requires_once")
        if not args.once:
            check_loopback(args.host)
            check_port(args.port)
        health: Path | None = None
        if not args.no_health:
            if args.health_file:
                health = Path(args.health_file)
            else:
                state_dir = env.get(STATE_DIR_ENV, "").strip() or DEFAULT_STATE_DIR
                health = Path(state_dir) / HEALTH_FILE_NAME
        reader: StatusReader | None = None
        if args.control:
            owner = env.get(OWNER_ID_ENV, "").strip()[:36]
            if not _UUID.fullmatch(owner):
                raise ExporterRefused("owner_unconfigured")
            reader = control_status_reader(owner, repo_factory=repo_factory)
    except ExporterRefused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2

    def render() -> str:
        return collect(health, reader).render()

    if args.once:
        try:
            out(render().rstrip("\n"))
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            out(json.dumps({"error": type(exc).__name__}))
            return 1
        return 0
    try:
        server = LoopbackMetricsServer(args.host, args.port, render)
    except ExporterRefused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    except OSError as exc:
        out(json.dumps({"error": type(exc).__name__, "errno": exc.errno}))
        return 1
    host, port = server.server_address[:2]
    LOG.info("metrics exporter: serving /metrics on %s:%s", host, port)
    if not serve:
        server.server_close()
        return 0
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    sys.exit(main())

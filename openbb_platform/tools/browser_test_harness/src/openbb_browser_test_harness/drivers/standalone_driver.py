"""Standalone HTTP driver (B1, #1723).

Spawns the widget_backend on a dynamically-allocated 127.0.0.1 port, hits each
step's endpoint via httpx, and returns StepResult observations.

Design spec: docs/superpowers/specs/2026-08-01-browser-test-harness-design.md §5.1

Key invariants (all P0/P1 fixes from the code review):

- **P0-2 subprocess/port management:** dynamic port allocation, readiness gate,
  process-group cleanup, crash-during-setup detection.
- **P0-3 auth-mode env safety:** subprocess env only (never os.environ), refuse
  to run if parent has conflicting PI_WIDGET_BACKEND_* set, only bind 127.0.0.1.
- **#1721 data path:** the child gets a random per-run bearer token, the
  synthetic demo account (``PI_ALLOW_DEMO_ACCOUNT``) and synthetic seeded
  stores, all behind the explicit child-only test switch; fixtures record the
  authorised paths with synthetic data.
- **P2-9 n/a sentinel:** "widget_visible" and "not_blank" observations are the
  string ``"n/a"`` in standalone mode, never ``True``.
- **§10 silent-failure guard:** ``run_step`` checks ``Popen.poll()`` on every
  step; if the subprocess died, the step short-circuits with
  ``error="backend_down"``.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .. import seeded_backend
from ..steps import ActionKind, Step, StepResult

#: ``<repo>/openbb_platform`` when the harness runs from a checkout.
_PLATFORM_ROOT = Path(__file__).resolve().parents[5]
#: Extension packages the backend imports; the child must load the checkout's
#: copy, not an editable install of another checkout (#1721). ``fmp_trading``
#: provides the intraday journal reader, alert model and risk gates (#1746).
_CHECKOUT_PACKAGES = ("portfolio_intel", "techtrade", "backtest", "fmp_trading")


#: OS plumbing a data-path child keeps from the parent (compared upper-case).
#: Everything else (home, credentials, provider keys, data roots) is dropped.
_CHILD_ENV_ALLOW = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONHASHSEED",
    }
)
#: Every MySQL client setting the backend reads points at a closed port.
_DEAD_DATABASE_ENV = {
    "DB_HOST": "127.0.0.1",
    "DB_PORT": "1",
    "DB_USER": "nobody",
    "DB_PASSWORD": "x",
    "DB_NAME": "nonexistent",
    "MYSQL_HOST": "127.0.0.1",
    "MYSQL_PORT": "1",
    "MYSQL_USER": "nobody",
    "MYSQL_PASSWORD": "x",
    "MYSQL_DATABASE": "nonexistent",
}


class HarnessSetupError(RuntimeError):
    """Raised when the harness cannot start safely."""


class BackendCrashedError(RuntimeError):
    """Raised when the spawned uvicorn crashed during setup or mid-run."""


def _allocate_port() -> int:
    """Ask the kernel for a free 127.0.0.1 port (bind 0 trick).

    Prevents port 6120 conflicts across concurrent CI shards and stale-run
    leaks (spec §5.1 P0-2).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _parent_auth_env_ok() -> tuple[bool, str]:
    """Refuse to run if parent env has conflicting PI_WIDGET_BACKEND_* set.

    Prevents silent auth disablement in a dev shell that happened to have
    production tokens loaded (spec §5.1 P0-3).

    Returns (ok, reason). If ok=False, ``reason`` names what to unset.
    """
    parent_mode = os.environ.get("PI_WIDGET_BACKEND_AUTH_MODE", "").strip()
    parent_token = os.environ.get("PI_WIDGET_BACKEND_TOKEN", "").strip()
    parent_demo = os.environ.get("PI_ALLOW_DEMO_ACCOUNT", "").strip()

    if parent_mode and parent_mode != "loopback-dev":
        return False, (
            f"parent PI_WIDGET_BACKEND_AUTH_MODE={parent_mode!r} conflicts with "
            "harness override. Unset it before running the harness."
        )
    if parent_token:
        return False, (
            "parent PI_WIDGET_BACKEND_TOKEN is set. The harness runs against a "
            "loopback-dev backend and must not run in a shell that has a "
            "production token loaded. Unset PI_WIDGET_BACKEND_TOKEN first."
        )
    if parent_demo:
        return False, (
            "parent PI_ALLOW_DEMO_ACCOUNT is set. The harness enables the "
            "synthetic demo account on its own child only; unset it first."
        )
    if os.environ.get(seeded_backend.TEST_SWITCH_ENV, "").strip():
        return False, (
            f"parent {seeded_backend.TEST_SWITCH_ENV} is set. The test switch is "
            "set on the harness child only; unset it first."
        )
    return True, ""


def checkout_pythonpath(existing: str = "") -> str:
    """Return PYTHONPATH putting this checkout's extension sources first."""
    roots = [
        str(_PLATFORM_ROOT / "extensions" / name)
        for name in _CHECKOUT_PACKAGES
        if (_PLATFORM_ROOT / "extensions" / name).is_dir()
    ]
    if existing:
        roots.append(existing)
    return os.pathsep.join(roots)


def sandbox_env(parent: dict[str, str], scratch: Path) -> dict[str, str]:
    """Return the data-path child's base env: OS plumbing only, home in scratch.

    The test token unlocks routes (intraday journals, paper sizer, execution
    audit, account scope) that read the user's home, MySQL or portfolio-api.
    A recorded fixture must never hold personal data, so the child gets no
    parent home, credentials, provider API keys or data-root overrides: home
    and every home-derived root live in ``scratch`` and the databases point
    at a closed port. Fixtures are synthetic and need no network data.
    """
    home = scratch / "home"
    env = {k: v for k, v in parent.items() if k.upper() in _CHILD_ENV_ALLOW}
    roots = {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_STATE_HOME": home / ".local" / "state",
        "XDG_CACHE_HOME": home / ".cache",
        "PI_INTRADAY_JOURNAL_ROOT": scratch / "journals",
        "PI_T5_EXECUTE_OUTPUT_DIR": scratch / "order_batches",
    }
    for path in roots.values():
        path.mkdir(parents=True, exist_ok=True)
    env.update({key: str(path) for key, path in roots.items()})
    # Paper account: an empty sqlite path reads as "no paper account yet".
    env["PI_PAPER_ENGINE"] = "sqlite"
    env["PI_PAPER_DB"] = str(scratch / "paper" / "paper.db")
    env["PI_T5_EXECUTION_AUDIT_DB"] = str(scratch / "execution-audit" / "audit.db")
    env["PI_OPS_JOBS_DB"] = str(scratch / "jobs.db")
    env.update(_DEAD_DATABASE_ENV)
    return env


def build_child_env(
    parent: dict[str, str],
    *,
    test_switch: bool,
    token: str = "",
    store_dir: Path | None = None,
) -> dict[str, str]:
    """Build the child backend env (never mutates ``parent`` or os.environ).

    The throwaway bearer token, the synthetic demo account and the seeded
    stores are test-only: they are granted only with ``test_switch=True`` and
    exist only in the returned child env. Without the switch the child is the
    plain loopback-dev backend, with the token and demo account off.

    With the switch the child env is built by :func:`sandbox_env` from OS
    plumbing only, so the token never reaches the parent's home, databases,
    provider keys or data roots.

    Raises:
        HarnessSetupError: a token or store directory without the switch, or
            the switch without a scratch ``store_dir``.
    """
    if (token or store_dir) and not test_switch:
        raise HarnessSetupError(
            "a harness test token or seeded stores need the explicit test "
            f"switch ({seeded_backend.TEST_SWITCH_ENV}=1); refusing"
        )
    if test_switch and store_dir is None:
        raise HarnessSetupError(
            "the data-path child needs a scratch store_dir for its home and "
            "data roots; refusing to inherit the parent's"
        )
    env = sandbox_env(parent, store_dir) if store_dir is not None else dict(parent)
    env["PI_WIDGET_BACKEND_AUTH_MODE"] = "loopback-dev"
    # Demo data is explicit (#1269).
    env["PI_DEMO_MODE"] = "fallback"
    env["PYTHONPATH"] = checkout_pythonpath(env.get("PYTHONPATH", ""))
    for key in (
        "PI_WIDGET_BACKEND_TOKEN",
        "PI_ALLOW_DEMO_ACCOUNT",
        "PI_HARNESS_TEST_MODE",
    ):
        env.pop(key, None)
    if test_switch:
        env[seeded_backend.TEST_SWITCH_ENV] = "1"
        env["PI_ALLOW_DEMO_ACCOUNT"] = "1"
        if token:
            env["PI_WIDGET_BACKEND_TOKEN"] = token
        if store_dir is not None:
            env.update(seeded_backend.seed_stores(store_dir))
    return env


@dataclass
class StandaloneDriver:
    """HTTP-only driver — no browser required.

    Usage::

        driver = StandaloneDriver()
        await driver.setup()
        try:
            for step in story.steps:
                result = await driver.run_step(step)
                ...
        finally:
            await driver.teardown()
    """

    #: Port the subprocess bound to (populated in setup())
    port: int = 0
    #: Base URL (populated in setup())
    base_url: str = ""
    #: Timeout for the readiness probe, seconds
    readiness_timeout_s: float = 10.0
    #: Timeout for each step's httpx call, seconds
    step_timeout_s: float = 5.0
    #: Subprocess handle (populated in setup())
    proc: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    #: Serve synthetic seeded stores behind a throwaway test token and the
    #: synthetic demo account (child env only). Off = plain loopback-dev.
    data_path: bool = True
    #: Scratch dir holding the seeded stores (populated in setup())
    _scratch: tempfile.TemporaryDirectory[str] | None = field(default=None, repr=False)
    #: Client (populated in setup())
    client: httpx.AsyncClient | None = field(default=None, repr=False)

    async def setup(self) -> None:
        """Spawn uvicorn, wait for readiness, verify env is safe.

        Raises:
            HarnessSetupError: if parent env is unsafe.
            BackendCrashedError: if the subprocess died before /widgets.json
                came up.
        """
        ok, reason = _parent_auth_env_ok()
        if not ok:
            raise HarnessSetupError(reason)

        self.port = _allocate_port()
        self.base_url = f"http://127.0.0.1:{self.port}"

        # Subprocess env only — NEVER os.environ[...] = ... in parent.
        # This is the P0-3 fix: mutation is scoped to the child.
        # With ``data_path`` the child gets a per-run random bearer token (sent
        # by the client below), the synthetic demo account and synthetic seeded
        # stores, so the authorised paths return data (#1721).
        token = secrets.token_urlsafe(24) if self.data_path else ""
        if self.data_path:
            self._scratch = tempfile.TemporaryDirectory(prefix="harness-seed-")
        child_env = build_child_env(
            dict(os.environ),
            test_switch=self.data_path,
            token=token,
            store_dir=Path(self._scratch.name) if self._scratch else None,
        )

        # Process-group flags per OS.
        popen_kwargs: dict[str, object] = {
            "env": child_env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            # POSIX: setsid so we can kill the whole group on teardown.
            popen_kwargs["start_new_session"] = True

        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                (
                    seeded_backend.APP_PATH
                    if self.data_path
                    else "openbb_portfolio_intel.widget_backend.main:app"
                ),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            **popen_kwargs,  # type: ignore[arg-type]
        )

        # Readiness gate: poll /widgets.json until it responds or timeout.
        # Also check Popen.poll() on every tick — crash-during-setup detection
        # (spec §5.1 P0-2).
        deadline = time.monotonic() + self.readiness_timeout_s
        interval_s = 0.1
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.step_timeout_s,
            headers={"Authorization": f"Bearer {token}"} if token else None,
        )
        last_error: Exception | None = None
        last_status: int | None = None
        while time.monotonic() < deadline:
            # Did the subprocess die mid-startup?
            rc = self.proc.poll()
            if rc is not None:
                stderr = self.proc.stderr.read() if self.proc.stderr else b""
                await self.teardown()
                raise BackendCrashedError(
                    f"uvicorn exited with code {rc} during setup. "
                    f"stderr: {stderr.decode(errors='replace')[:2000]}"
                )
            try:
                resp = await self.client.get("/widgets.json")
                if resp.status_code == 200:
                    return
                # Server answered but is not healthy: a real failure, not a
                # connection problem (callers distinguish the two).
                last_status = resp.status_code
                last_error = None
            except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                last_status = None
            await asyncio.sleep(interval_s)

        # Deadline exceeded.
        await self.teardown()
        raise HarnessSetupError(
            f"Backend did not become ready in {self.readiness_timeout_s}s "
            f"(last error: {last_error!r}, last status: {last_status})"
        )

    async def teardown(self) -> None:
        """Kill the process group and close the client. Idempotent."""
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        if self.proc is not None and self.proc.poll() is None:
            # SIGTERM first (CTRL_BREAK_EVENT on Windows), then SIGKILL after 5s.
            try:
                if sys.platform == "win32":
                    self.proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                # Process already gone.
                pass
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        self.proc = None
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None

    async def run_step(self, step: Step) -> StepResult:
        """Execute one step and return the observation.

        Silent-failure guard: check Popen.poll() FIRST. If the subprocess is
        gone, short-circuit with error="backend_down" — never proceed to
        httpx and hang or silently pass (spec §10).
        """
        # Backend health check FIRST.
        if self.proc is None or self.proc.poll() is not None:
            return StepResult(
                step_id=step.id,
                ok=False,
                duration_ms=0,
                screenshot_path=None,
                observations={
                    "widget_visible": "n/a",
                    "not_blank": "n/a",
                },
                error="backend_down",
            )

        # ACTION-specific behavior.
        if step.endpoint is None:
            # NAVIGATE / SCREENSHOT with no endpoint — no-op in standalone mode.
            return StepResult(
                step_id=step.id,
                ok=True,
                duration_ms=0,
                screenshot_path=None,
                observations={
                    "widget_visible": "n/a",
                    "not_blank": "n/a",
                    "note": "endpoint=None; no-op in standalone mode",
                },
                error=None,
            )

        # Endpoint hit.
        assert self.client is not None
        path = step.endpoint if step.endpoint.startswith("/") else f"/{step.endpoint}"
        start = time.monotonic()
        try:
            resp = await self.client.get(path, params=step.params)
        except httpx.HTTPError as exc:
            return StepResult(
                step_id=step.id,
                ok=False,
                duration_ms=int((time.monotonic() - start) * 1000),
                screenshot_path=None,
                observations={"widget_visible": "n/a", "not_blank": "n/a"},
                error=f"http_error: {type(exc).__name__}",
            )
        duration_ms = int((time.monotonic() - start) * 1000)

        # Assertion: status matches.
        ok = resp.status_code == step.expected_status
        observations: dict[str, object] = {
            "status_code": resp.status_code,
            "widget_visible": "n/a",  # P2-9: cannot verify without a browser
            "not_blank": "n/a",  # P2-9
        }
        # For assertion-kind steps, also capture the body preview so a failure
        # is diagnostic. For observe-kind steps, just record row count.
        if step.action == ActionKind.ASSERT:
            try:
                observations["body_preview"] = str(resp.json())[:500]
            except ValueError:
                observations["body_preview"] = resp.text[:500]
        else:
            try:
                body = resp.json()
                if isinstance(body, list):
                    observations["row_count"] = len(body)
                elif isinstance(body, dict):
                    observations["key_count"] = len(body)
            except ValueError:
                observations["body_len"] = len(resp.text)

        return StepResult(
            step_id=step.id,
            ok=ok,
            duration_ms=duration_ms,
            screenshot_path=None,
            observations=observations,
            error=(
                None
                if ok
                else f"expected_status={step.expected_status} got_status={resp.status_code}"
            ),
        )

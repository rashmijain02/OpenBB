"""Owner session and CSRF for the import wizard's mutating controls (#1558).

The widget bearer token (``IMPORT_WIZARD_TOKEN``) is shared with Workspace
widgets, so it is not enough to change connector policy (PRD 15.2). Mutating
control routes therefore also need:

1. an owner session, opened by ``POST /owner/session`` with the owner secret
   (``IMPORT_WIZARD_OWNER_SECRET_FILE`` wins over ``IMPORT_WIZARD_OWNER_SECRET``;
   read per request). The answer sets an ``HttpOnly; Secure; SameSite=Strict``
   cookie holding a random session id, scoped to
   ``IMPORT_WIZARD_OWNER_COOKIE_PATH`` (default ``/import``: the gateway serves
   this app under ``handle_path /import/*``, so other apps on the same origin
   never receive the cookie);
2. the session's synchronizer CSRF token in the ``X-CSRF-Token`` header, compared
   in constant time with the token bound to that session.

Fail closed (503, with an operator log line that never carries the secret): no
owner secret, an owner secret equal to the widget token, or a weak one (fewer
than ``MIN_SECRET_LENGTH`` characters or fewer than ``MIN_SECRET_DISTINCT``
distinct characters; ``init_secrets.py`` generates 256 bits). Sessions live in
memory with an absolute TTL; a restart logs the owner out. The single owner
(D1) is ``IMPORT_WIZARD_OWNER_ID``. ``IMPORT_WIZARD_OWNER_COOKIE_SECURE=0``
drops the ``Secure`` flag for a plain-HTTP loopback deployment only.

Login lockout, and its trade-off
--------------------------------
Every widget-token holder can reach ``POST /owner/session``. A single global
failure counter would let any of them lock the owner out, so wrong secrets are
counted per source: ``MAX_FAILURES`` within ``LOCKOUT_SECONDS`` lock that
source only. The source is the direct TCP peer. ``X-Forwarded-For`` is used
only when the peer is a configured proxy (``IMPORT_WIZARD_TRUSTED_PROXIES``:
comma-separated IPs, CIDRs or host names such as compose's ``gateway``), and
then only its right-most entry, which that proxy appended itself; a client
cannot choose its bucket by forging the header. A global ceiling
(``GLOBAL_MAX_FAILURES`` in the same window) remains as a backstop, so a
token holder spread over many sources can still lock login for everyone for
``LOCKOUT_SECONDS``. That denial of service is accepted: it is bounded in
time, it needs the widget token, and it caps online guessing at
``GLOBAL_MAX_FAILURES`` per window against a >= 128-bit secret. The lock check,
the secret check and the failure record run under one lock with no ``await``
between them (:meth:`OwnerSessions.attempt_login`), so concurrent requests
cannot all pass the check before any failure is counted.

Nothing here logs or returns the secret, session id, CSRF token or client
address.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, Request

from portfolio_utils.portfolio_db.wire_contract import NOT_CONFIGURED_503

LOG = logging.getLogger("portfolio_utils.import_wizard.owner_auth")

SECRET_ENV = "IMPORT_WIZARD_OWNER_SECRET"  # noqa: S105  # nosec B105 - env name
SECRET_FILE_ENV = "IMPORT_WIZARD_OWNER_SECRET_FILE"  # noqa: S105  # nosec B105
OWNER_ID_ENV = "IMPORT_WIZARD_OWNER_ID"
COOKIE_SECURE_ENV = "IMPORT_WIZARD_OWNER_COOKIE_SECURE"
COOKIE_PATH_ENV = "IMPORT_WIZARD_OWNER_COOKIE_PATH"
TRUSTED_PROXIES_ENV = "IMPORT_WIZARD_TRUSTED_PROXIES"
COOKIE_NAME = "iw_owner_session"
DEFAULT_COOKIE_PATH = "/import"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TTL_SECONDS = 30 * 60
MAX_FAILURES = 5  # per source, within LOCKOUT_SECONDS
GLOBAL_MAX_FAILURES = 25  # all sources together: backstop
LOCKOUT_SECONDS = 300
MAX_TRACKED_SOURCES = 1024
MIN_SECRET_LENGTH = 32  # init_secrets.py writes 43 url-safe chars (256 bits)
MIN_SECRET_DISTINCT = 8
RESOLVE_TTL_SECONDS = 60.0
_COOKIE_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}$")


class OwnerAuthError(Exception):
    """The request does not carry a valid owner session and CSRF token."""


class LoginLocked(OwnerAuthError):
    """Login is locked for this source (or globally) after repeated failures."""


def configured_owner_secret() -> str:
    """Return the owner secret (file wins, read per request), or ``""``."""
    path = os.environ.get(SECRET_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", SECRET_FILE_ENV)
            return ""
    return os.environ.get(SECRET_ENV, "").strip()


def configured_owner_id() -> str:
    """Return the single owner id (D1), or ``""``."""
    return os.environ.get(OWNER_ID_ENV, "").strip()[:36]


def cookie_secure() -> bool:
    """Return whether the session cookie carries ``Secure`` (default yes)."""
    return os.environ.get(COOKIE_SECURE_ENV, "1").strip() != "0"


def cookie_path() -> str:
    """Return the session cookie ``Path`` (the app's mount prefix)."""
    value = os.environ.get(COOKIE_PATH_ENV, "").strip()
    if not value:
        return DEFAULT_COOKIE_PATH
    if not _COOKIE_PATH_RE.match(value):
        LOG.warning(
            "%s is not a plain absolute path; using the default", COOKIE_PATH_ENV
        )
        return DEFAULT_COOKIE_PATH
    return value


def secret_is_strong(secret: str) -> bool:
    """Return whether ``secret`` meets the minimum owner-secret strength."""
    return len(secret) >= MIN_SECRET_LENGTH and len(set(secret)) >= MIN_SECRET_DISTINCT


def config_problem(widget_token: str) -> str | None:
    """Return why owner auth is unusable (no secret values), or ``None``."""
    expected = configured_owner_secret()
    if not expected:
        return "owner secret is not configured"
    if widget_token and hmac.compare_digest(expected.encode(), widget_token.encode()):
        return "owner secret equals the widget token"
    if not secret_is_strong(expected):
        return (
            f"owner secret is too weak (need >= {MIN_SECRET_LENGTH} characters, "
            f">= {MIN_SECRET_DISTINCT} distinct)"
        )
    if not configured_owner_id():
        return f"{OWNER_ID_ENV} is not set"
    return None


def log_startup_check(widget_token: str) -> None:
    """Log one operator line when owner auth will refuse logins (startup)."""
    problem = config_problem(widget_token)
    if problem:
        LOG.warning("owner login disabled (503): %s", problem)


_resolved: dict[str, tuple[float, tuple[str, ...]]] = {}
_resolved_lock = threading.Lock()


def _resolve(name: str) -> tuple[str, ...]:
    """Return the addresses of a trusted proxy host name (cached briefly)."""
    now = time.monotonic()
    with _resolved_lock:
        hit = _resolved.get(name)
    if hit and now - hit[0] < RESOLVE_TTL_SECONDS:
        return hit[1]
    try:
        infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
        found = tuple(sorted({str(info[4][0]) for info in infos}))
    except (OSError, UnicodeError):
        found = ()
    with _resolved_lock:
        _resolved[name] = (now, found)
    return found


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _trusted_proxy(peer: str) -> bool:
    address = _ip(peer)
    if address is None:
        return False
    for raw in os.environ.get(TRUSTED_PROXIES_ENV, "").split(","):
        entry = raw.strip()
        if not entry:
            continue
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
            continue
        except ValueError:
            pass
        if re.fullmatch(r"[A-Za-z0-9.-]{1,253}", entry) and peer in _resolve(entry):
            return True
    return False


def client_key(request: Request) -> str:
    """Return the lockout source for ``request``: its client address.

    The direct peer, unless that peer is a trusted proxy; then the right-most
    ``X-Forwarded-For`` entry (the address that proxy itself saw). May resolve
    trusted proxy host names, so call it off the event loop.
    """
    peer = request.client.host if request.client else ""
    if peer and _trusted_proxy(peer):
        forwarded = request.headers.get("x-forwarded-for", "")
        last = forwarded.rsplit(",", 1)[-1].strip() if forwarded else ""
        if _ip(last) is not None:
            return last
    return peer or "-"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Session:
    owner_id: str
    csrf: str
    expires: float


class OwnerSessions:
    """In-memory owner sessions keyed by the session id's SHA-256."""

    def __init__(
        self,
        ttl_seconds: int = SESSION_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl_seconds
        self.clock = clock
        self._sessions: dict[str, _Session] = {}
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._global_failures: list[float] = []
        self._global_locked_until = 0.0
        self._lock = threading.Lock()
        self._login_lock = threading.Lock()

    def create(self, owner_id: str) -> tuple[str, str]:
        """Open a session; return ``(session_id, csrf_token)``."""
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._sessions = {
                k: s for k, s in self._sessions.items() if s.expires > now
            }
            self._sessions[_digest(sid)] = _Session(owner_id, csrf, now + self.ttl)
        return sid, csrf

    def validate(self, session_id: str, csrf: str) -> str:
        """Return the session's owner id or raise :class:`OwnerAuthError`."""
        if not session_id or not csrf:
            raise OwnerAuthError("owner session and CSRF token required")
        with self._lock:
            found = self._sessions.get(_digest(session_id))
        if found is None or found.expires <= self.clock():
            raise OwnerAuthError("owner session required")
        if not hmac.compare_digest(found.csrf.encode(), csrf.encode()):
            raise OwnerAuthError("CSRF token mismatch")
        return found.owner_id

    def session_owner(self, session_id: str) -> str:
        """Return a live session's owner id (no CSRF: read-only GETs only)."""
        if not session_id:
            raise OwnerAuthError("owner session required")
        with self._lock:
            found = self._sessions.get(_digest(session_id))
        if found is None or found.expires <= self.clock():
            raise OwnerAuthError("owner session required")
        return found.owner_id

    def end(self, session_id: str) -> None:
        """Forget a session."""
        with self._lock:
            self._sessions.pop(_digest(session_id), None)

    def locked(self, source: str = "-") -> bool:
        """Return whether login is locked for ``source`` (or for everyone)."""
        now = self.clock()
        with self._lock:
            return now < self._global_locked_until or now < self._locked_until.get(
                source, 0.0
            )

    def record_failure(self, source: str = "-") -> None:
        """Count a wrong secret; lock the source, or everyone, past the limits."""
        now = self.clock()
        with self._lock:
            self._prune(now)
            mine = self._failures.setdefault(source, [])
            mine.append(now)
            if len(mine) >= MAX_FAILURES:
                self._locked_until[source] = now + LOCKOUT_SECONDS
                self._failures.pop(source, None)
            self._global_failures.append(now)
            if len(self._global_failures) >= GLOBAL_MAX_FAILURES:
                self._global_locked_until = now + LOCKOUT_SECONDS
                self._global_failures = []

    def record_success(self, source: str = "-") -> None:
        """Reset ``source``'s failure window (the global window stays)."""
        with self._lock:
            self._failures.pop(source, None)

    def attempt_login(self, source: str, check: Callable[[], None]) -> None:
        """Run ``check`` unless locked; count a 403 from it as a failure.

        The lock check, ``check`` and the failure record are one critical
        section, so concurrent attempts are evaluated one at a time and at
        most ``MAX_FAILURES`` per source are ever evaluated in a window.
        Raises :class:`LoginLocked` or whatever ``check`` raises.
        """
        with self._login_lock:
            if self.locked(source):
                raise LoginLocked("too many attempts")
            try:
                check()
            except HTTPException as exc:
                if exc.status_code == 403:
                    self.record_failure(source)
                raise
            self.record_success(source)

    def _prune(self, now: float) -> None:
        """Drop expired windows and locks; bound the tracked sources (locked)."""
        self._global_failures = [
            t for t in self._global_failures if now - t < LOCKOUT_SECONDS
        ]
        for key in list(self._failures):
            kept = [t for t in self._failures[key] if now - t < LOCKOUT_SECONDS]
            if kept:
                self._failures[key] = kept
            else:
                del self._failures[key]
        for key in [k for k, until in self._locked_until.items() if until <= now]:
            del self._locked_until[key]
        while len(self._failures) >= MAX_TRACKED_SOURCES:
            oldest = min(self._failures, key=lambda k: self._failures[k][-1])
            del self._failures[oldest]


def check_login(secret: str, widget_token: str) -> None:
    """Raise :class:`HTTPException` unless ``secret`` is the owner secret."""
    problem = config_problem(widget_token)
    if problem:
        # A missing, weak or widget-equal owner secret (or no owner id) gives
        # no authority beyond the widget token: fail closed.
        LOG.warning("owner login refused (503): %s", problem)
        raise HTTPException(
            503,
            {"message": "owner authentication not configured", **NOT_CONFIGURED_503},
        )
    expected = configured_owner_secret()
    if not hmac.compare_digest(secret.encode(), expected.encode()):
        raise HTTPException(403, {"message": "owner authentication failed"})


def require_owner(request: Request, sessions: OwnerSessions) -> str:
    """Return the owner id of a valid session + CSRF token, else 403."""
    sid = request.cookies.get(COOKIE_NAME, "")
    csrf = request.headers.get(CSRF_HEADER, "")
    try:
        owner = sessions.validate(sid, csrf)
    except OwnerAuthError as exc:
        LOG.info("owner control refused: %s", type(exc).__name__)
        raise HTTPException(
            403, {"message": "owner session and CSRF token required"}
        ) from exc
    if owner != configured_owner_id():
        raise HTTPException(403, {"message": "owner session required"})
    return owner


def require_owner_session(request: Request, sessions: OwnerSessions) -> str:
    """Return the owner id of a valid session cookie, else 403.

    For read-only GETs that still need the owner (no state change, so no CSRF
    token); anything that writes uses :func:`require_owner`.
    """
    try:
        owner = sessions.session_owner(request.cookies.get(COOKIE_NAME, ""))
    except OwnerAuthError as exc:
        LOG.info("owner read refused: %s", type(exc).__name__)
        raise HTTPException(403, {"message": "owner session required"}) from exc
    if owner != configured_owner_id():
        raise HTTPException(403, {"message": "owner session required"})
    return owner

"""Owner session and CSRF for the import wizard's mutating controls (#1558).

The widget bearer token (``IMPORT_WIZARD_TOKEN``) is shared with Workspace
widgets, so it is not enough to change connector policy (PRD 15.2). Mutating
control routes therefore also need:

1. an owner session, opened by ``POST /owner/session`` with the owner secret
   (``IMPORT_WIZARD_OWNER_SECRET_FILE`` wins over ``IMPORT_WIZARD_OWNER_SECRET``;
   read per request). The answer sets an ``HttpOnly; Secure; SameSite=Strict``
   cookie holding a random session id;
2. the session's synchronizer CSRF token in the ``X-CSRF-Token`` header, compared
   in constant time with the token bound to that session.

Fail closed: no owner secret, or an owner secret equal to the widget token,
answers 503. Repeated wrong secrets lock login for a while (429). Sessions live
in memory with an absolute TTL; a restart logs the owner out. The single owner
(D1) is ``IMPORT_WIZARD_OWNER_ID``. ``IMPORT_WIZARD_OWNER_COOKIE_SECURE=0``
drops the ``Secure`` flag for a plain-HTTP loopback deployment only.

Nothing here logs or returns the secret, session id or CSRF token.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, Request

LOG = logging.getLogger("portfolio_utils.import_wizard.owner_auth")

SECRET_ENV = "IMPORT_WIZARD_OWNER_SECRET"  # noqa: S105  # nosec B105 - env name
SECRET_FILE_ENV = "IMPORT_WIZARD_OWNER_SECRET_FILE"  # noqa: S105  # nosec B105
OWNER_ID_ENV = "IMPORT_WIZARD_OWNER_ID"
COOKIE_SECURE_ENV = "IMPORT_WIZARD_OWNER_COOKIE_SECURE"
COOKIE_NAME = "iw_owner_session"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TTL_SECONDS = 30 * 60
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300


class OwnerAuthError(Exception):
    """The request does not carry a valid owner session and CSRF token."""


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
        self._failures: list[float] = []
        self._locked_until = 0.0
        self._lock = threading.Lock()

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

    def end(self, session_id: str) -> None:
        """Forget a session."""
        with self._lock:
            self._sessions.pop(_digest(session_id), None)

    def locked(self) -> bool:
        """Return whether login is locked after repeated failures."""
        with self._lock:
            return self.clock() < self._locked_until

    def record_failure(self) -> None:
        """Count a wrong secret; lock login after ``MAX_FAILURES`` in a window."""
        now = self.clock()
        with self._lock:
            self._failures = [t for t in self._failures if now - t < LOCKOUT_SECONDS]
            self._failures.append(now)
            if len(self._failures) >= MAX_FAILURES:
                self._locked_until = now + LOCKOUT_SECONDS
                self._failures = []

    def record_success(self) -> None:
        """Reset the failure window."""
        with self._lock:
            self._failures = []


def check_login(secret: str, widget_token: str) -> None:
    """Raise :class:`HTTPException` unless ``secret`` is the owner secret."""
    expected = configured_owner_secret()
    if not expected or (
        widget_token and hmac.compare_digest(expected.encode(), widget_token.encode())
    ):
        # A missing owner secret, or one equal to the widget token, gives no
        # authority beyond the widget token: fail closed.
        raise HTTPException(503, {"message": "owner authentication not configured"})
    if not configured_owner_id():
        raise HTTPException(503, {"message": "owner authentication not configured"})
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

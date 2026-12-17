"""One place that turns a MySQL TLS mode into PyMySQL keyword arguments (#1610).

PyMySQL treats a missing or empty ``ssl`` argument as PREFERRED: it tries TLS
but silently falls back to plaintext when the server (or anyone on the path)
does not offer it. ``Connection._ssl_required`` is True only when a non-empty
``ssl`` dict is passed, so every TLS mode here passes one.

Modes:

* ``required`` (default for the Portfolio Data Platform): TLS is mandatory and
  there is no plaintext fallback. The server certificate is not verified.
* ``verify``: TLS is mandatory and the server certificate and host name are
  verified against a CA bundle (PEM file).
* ``disabled``: plain TCP. Accepted only for a loopback host.

Settings: a component with prefix ``P`` reads ``P + "TLS"`` (mode) and
``P + "TLS_CA"`` (CA bundle path, ``verify`` only). For example
``PDP_PORTFOLIO_DB_TLS`` and ``PDP_PORTFOLIO_DB_TLS_CA``.

The legacy ``DB_*`` connections (import wizard and the legacy scripts) keep
their current behaviour unless ``PORTFOLIO_DB_TLS`` is set. See
:func:`opt_in_tls_kwargs`.

Errors carry a fixed category code, never a host, path or setting value.
"""

from __future__ import annotations

import os
import ssl
import stat
from collections.abc import Mapping
from typing import Any

REQUIRED = "required"
VERIFY = "verify"
DISABLED = "disabled"
TLS_MODES = frozenset({REQUIRED, VERIFY, DISABLED})
DEFAULT_TLS_MODE = REQUIRED
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Opt-in setting prefix for the legacy ``DB_*`` connections (import wizard and
#: legacy scripts): ``PORTFOLIO_DB_TLS`` and ``PORTFOLIO_DB_TLS_CA``.
LEGACY_TLS_ENV_PREFIX = "PORTFOLIO_DB_"


class DbTlsError(ValueError):
    """A TLS setting is invalid or not allowed; ``code`` is a fixed category."""

    def __init__(self, code: str) -> None:
        """Store the category code (no values in the message)."""
        super().__init__(f"database TLS refused: {code}")
        self.code = code


def is_loopback(host: str | None) -> bool:
    """Return True for a loopback host name or address."""
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def normalize_mode(mode: str | None, default: str = DEFAULT_TLS_MODE) -> str:
    """Return the lower-case mode (``default`` when empty); refuse unknown ones."""
    value = (mode or "").strip().lower() or default
    if value not in TLS_MODES:
        raise DbTlsError("tls_mode_invalid")
    return value


def tls_kwargs(mode: str, host: str | None, ca: str | None = None) -> dict[str, Any]:
    """Return the PyMySQL TLS keyword arguments for ``mode``.

    Raises :class:`DbTlsError` for an unknown mode, ``disabled`` on a
    non-loopback host, or ``verify`` without a readable, non-empty CA file.
    """
    mode = normalize_mode(mode)
    if mode == DISABLED:
        if not is_loopback(host):
            raise DbTlsError("tls_disabled_non_loopback")
        return {"ssl_disabled": True}
    if mode == VERIFY:
        if not ca:
            raise DbTlsError("tls_ca_missing")
        try:
            info = os.stat(ca)
        except OSError:
            raise DbTlsError("tls_ca_missing") from None
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise DbTlsError("tls_ca_missing")
        return {
            "ssl": {
                "ca": ca,
                "check_hostname": True,
                "verify_mode": ssl.CERT_REQUIRED,
            }
        }
    return {"ssl": {"check_hostname": False, "verify_mode": ssl.CERT_NONE}}


def tls_kwargs_from_env(
    env_prefix: str,
    host: str | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read ``<env_prefix>TLS`` (default ``required``) and ``<env_prefix>TLS_CA``."""
    env = os.environ if env is None else env
    return tls_kwargs(
        env.get(f"{env_prefix}TLS") or DEFAULT_TLS_MODE,
        host,
        (env.get(f"{env_prefix}TLS_CA") or "").strip() or None,
    )


def opt_in_tls_kwargs(
    host: str | None, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """TLS kwargs for the legacy ``DB_*`` connections, only when opted in.

    Returns ``{}`` (PyMySQL's current PREFERRED behaviour) unless
    ``PORTFOLIO_DB_TLS`` is set; then it behaves like :func:`tls_kwargs_from_env`.

    TODO(#1610): owner G2 decision to make ``required`` the default here too.
    """
    env = os.environ if env is None else env
    if not (env.get(f"{LEGACY_TLS_ENV_PREFIX}TLS") or "").strip():
        return {}
    return tls_kwargs_from_env(LEGACY_TLS_ENV_PREFIX, host, env)


def apply_opt_in_tls(params: dict[str, Any]) -> dict[str, Any]:
    """Add the opt-in TLS kwargs to a PyMySQL ``params`` dict (in place).

    For the legacy scripts that build ``params`` from ``DatabaseConfig``.
    Returns the same dict. No change unless ``PORTFOLIO_DB_TLS`` is set.
    TODO(#1610): owner G2 decision to make ``required`` the default.
    """
    params.update(opt_in_tls_kwargs(params.get("host")))
    return params

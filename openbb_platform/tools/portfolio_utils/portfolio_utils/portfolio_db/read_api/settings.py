"""Reader connection settings (#1560, FS-019; privileges.md section 5).

The read API connects as the ``pdp_reader`` principal through its **own**
settings block, ``PDP_PORTFOLIO_DB_HOST/PORT/USER/PASSWORD/NAME``. Every value
is required: there is no default host or port and no fallback to ``DB_*``,
``MYSQL_*``, ``user_settings.json`` or the FMP cache configuration. Only the
canonical schema (or a generated ``pdp_test_*`` throwaway schema) is accepted.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ...db_tls import DbTlsError, tls_kwargs

ENV_PREFIX = "PDP_PORTFOLIO_DB_"
SETTING_NAMES = ("HOST", "PORT", "USER", "PASSWORD", "NAME")
#: Optional: ``<prefix>TLS`` (``required`` default, ``verify``, ``disabled`` on
#: loopback only) and ``<prefix>TLS_CA`` (CA bundle for ``verify``); #1610.
TLS_SETTING = "TLS"
TLS_CA_SETTING = "TLS_CA"
CANONICAL_DATABASE = "openbb_portfolio"
#: The synthetic-only demo schema (#1686); never holds real data.
DEMO_DATABASE = CANONICAL_DATABASE + "_demo"
_TEST_SCHEMA = re.compile(r"pdp_test_[a-z0-9_]{1,48}")
CONNECT_TIMEOUT_S = 5
READ_TIMEOUT_S = 15
#: #1653 3.6 (owner Q7): an as-known-at cut within this horizon of the reader's
#: clock may still gain rows from a publish that has not committed yet; it is
#: answered with the ``as_known_at_unsettled`` warning.
SETTLE_HORIZON = timedelta(minutes=5)


class ReaderConfigError(ValueError):
    """A reader setting is missing or not allowed (names only, no values)."""


def allowed_database(name: str) -> bool:
    """Return True for the canonical schema or a throwaway test schema."""
    return name in (CANONICAL_DATABASE, DEMO_DATABASE) or bool(
        _TEST_SCHEMA.fullmatch(name)
    )


@dataclass(frozen=True)
class ReaderSettings:
    """Validated reader connection settings (password hidden from repr)."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    database: str
    tls: str = "required"
    tls_ca: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ReaderSettings:
        """Read ``PDP_PORTFOLIO_DB_*`` only; raise on anything missing."""
        env = os.environ if env is None else env
        values = {n: (env.get(ENV_PREFIX + n) or "").strip() for n in SETTING_NAMES}
        missing = [ENV_PREFIX + n for n, v in values.items() if not v]
        if missing:
            raise ReaderConfigError("missing settings: " + ", ".join(missing))
        try:
            port = int(values["PORT"])
        except ValueError:
            raise ReaderConfigError(f"{ENV_PREFIX}PORT is not a number") from None
        if not 1 <= port <= 65535:
            raise ReaderConfigError(f"{ENV_PREFIX}PORT is out of range")
        if not allowed_database(values["NAME"]):
            raise ReaderConfigError(
                f"{ENV_PREFIX}NAME must be {CANONICAL_DATABASE!r} "
                "(the FMP cache and mirror schemas are refused)"
            )
        tls = (env.get(ENV_PREFIX + TLS_SETTING) or "required").strip().lower()
        tls_ca = (env.get(ENV_PREFIX + TLS_CA_SETTING) or "").strip() or None
        try:
            tls_kwargs(tls, values["HOST"], tls_ca)
        except DbTlsError as exc:
            raise ReaderConfigError(f"{ENV_PREFIX}TLS: {exc.code}") from None
        return cls(
            values["HOST"],
            port,
            values["USER"],
            values["PASSWORD"],
            values["NAME"],
            tls,
            tls_ca,
        )

    def connect(self) -> Any:
        """Open a pymysql connection (autocommit off, bounded timeouts)."""
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database,
            charset="utf8mb4",
            autocommit=False,
            connect_timeout=CONNECT_TIMEOUT_S,
            read_timeout=READ_TIMEOUT_S,
            write_timeout=READ_TIMEOUT_S,
            **tls_kwargs(self.tls, self.host, self.tls_ca),
        )

"""Mirror reader connection settings (#1561, FS-020; privileges.md section 2).

The restricted mirror API connects as the ``pdp_mirror_reader`` principal
through ``PDP_MIRROR_DB_HOST/PORT/USER/PASSWORD/NAME`` only. Every value is
required: there is no default host or port and no fallback to ``DB_*``,
``MYSQL_*``, ``PDP_PORTFOLIO_DB_*``, ``user_settings.json`` or the FMP cache
configuration. Only the mirror schema (or a throwaway test schema) is accepted.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ...db_tls import DbTlsError, tls_kwargs

ENV_PREFIX = "PDP_MIRROR_DB_"
SETTING_NAMES = ("HOST", "PORT", "USER", "PASSWORD", "NAME")
#: Optional: ``<prefix>TLS`` (``required`` default, ``verify``, ``disabled`` on
#: loopback only) and ``<prefix>TLS_CA`` (CA bundle for ``verify``); #1610.
TLS_SETTING = "TLS"
TLS_CA_SETTING = "TLS_CA"
MIRROR_DATABASE = "openbb_snaptrade_cache"
#: The synthetic-only demo schema (#1686); never holds real data.
DEMO_DATABASE = MIRROR_DATABASE + "_demo"
_TEST_SCHEMA = re.compile(r"pdp_(?:test|smoke_m)_[a-z0-9_]{1,48}")
CONNECT_TIMEOUT_S = 5
READ_TIMEOUT_S = 15


class MirrorReaderConfigError(ValueError):
    """A mirror reader setting is missing or not allowed (names only)."""


def allowed_database(name: str) -> bool:
    """Return True for the mirror schema or a throwaway test schema."""
    return name in (MIRROR_DATABASE, DEMO_DATABASE) or bool(
        _TEST_SCHEMA.fullmatch(name)
    )


@dataclass(frozen=True)
class MirrorReaderSettings:
    """Validated mirror reader connection settings (password hidden)."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    database: str
    tls: str = "required"
    tls_ca: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MirrorReaderSettings:
        """Read ``PDP_MIRROR_DB_*`` only; raise on anything missing."""
        env = os.environ if env is None else env
        values = {n: (env.get(ENV_PREFIX + n) or "").strip() for n in SETTING_NAMES}
        missing = [ENV_PREFIX + n for n, v in values.items() if not v]
        if missing:
            raise MirrorReaderConfigError("missing settings: " + ", ".join(missing))
        try:
            port = int(values["PORT"])
        except ValueError:
            raise MirrorReaderConfigError(f"{ENV_PREFIX}PORT is not a number") from None
        if not 1 <= port <= 65535:
            raise MirrorReaderConfigError(f"{ENV_PREFIX}PORT is out of range")
        if not allowed_database(values["NAME"]):
            raise MirrorReaderConfigError(
                f"{ENV_PREFIX}NAME must be {MIRROR_DATABASE!r} "
                "(the FMP cache and canonical schemas are refused)"
            )
        tls = (env.get(ENV_PREFIX + TLS_SETTING) or "required").strip().lower()
        tls_ca = (env.get(ENV_PREFIX + TLS_CA_SETTING) or "").strip() or None
        try:
            tls_kwargs(tls, values["HOST"], tls_ca)
        except DbTlsError as exc:
            raise MirrorReaderConfigError(f"{ENV_PREFIX}TLS: {exc.code}") from None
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

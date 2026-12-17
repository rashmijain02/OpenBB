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
from typing import Any

ENV_PREFIX = "PDP_PORTFOLIO_DB_"
SETTING_NAMES = ("HOST", "PORT", "USER", "PASSWORD", "NAME")
CANONICAL_DATABASE = "openbb_portfolio"
_TEST_SCHEMA = re.compile(r"pdp_test_[a-z0-9_]{1,48}")
CONNECT_TIMEOUT_S = 5
READ_TIMEOUT_S = 15


class ReaderConfigError(ValueError):
    """A reader setting is missing or not allowed (names only, no values)."""


def allowed_database(name: str) -> bool:
    """Return True for the canonical schema or a throwaway test schema."""
    return name == CANONICAL_DATABASE or bool(_TEST_SCHEMA.fullmatch(name))


@dataclass(frozen=True)
class ReaderSettings:
    """Validated reader connection settings (password hidden from repr)."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    database: str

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
        return cls(
            values["HOST"], port, values["USER"], values["PASSWORD"], values["NAME"]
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
        )

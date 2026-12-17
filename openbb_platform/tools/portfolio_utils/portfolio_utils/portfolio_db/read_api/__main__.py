"""Serve the read API on loopback: ``python -m portfolio_utils.portfolio_db.read_api``.

Binds ``127.0.0.1`` only (port ``PDP_READ_API_PORT``, default 8790). Needs
``PDP_PORTFOLIO_DB_*`` (reader principal), ``PDP_READ_API_TOKEN[_FILE]`` and
``PDP_READ_API_OWNER_ID``.
"""

from __future__ import annotations

import os

from .router import create_app

HOST = "127.0.0.1"
DEFAULT_PORT = 8790


def main() -> None:
    """Run uvicorn on the loopback interface."""
    import uvicorn  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    port = int(os.environ.get("PDP_READ_API_PORT", str(DEFAULT_PORT)))
    uvicorn.run(create_app(), host=HOST, port=port, log_level="warning")


if __name__ == "__main__":
    main()

"""Serve the mirror API on loopback: ``python -m portfolio_utils.snaptrade_cache.read_api``.

Binds ``127.0.0.1`` only (port ``PDP_MIRROR_API_PORT``, default 8791). Needs
``PDP_MIRROR_DB_*`` (``pdp_mirror_reader`` principal),
``PDP_MIRROR_API_TOKEN[_FILE]``, ``PDP_MIRROR_API_OWNER_ID`` and
``PDP_MIRROR_API_BINDING_ID``.
"""

from __future__ import annotations

import os

from .router import create_app

HOST = "127.0.0.1"
DEFAULT_PORT = 8791


def main() -> None:
    """Run uvicorn on the loopback interface."""
    import uvicorn  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    port = int(os.environ.get("PDP_MIRROR_API_PORT", str(DEFAULT_PORT)))
    uvicorn.run(create_app(), host=HOST, port=port, log_level="warning")


if __name__ == "__main__":
    main()

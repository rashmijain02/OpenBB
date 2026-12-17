"""Restricted, read-only source-mirror API (#1561, FS-020).

Metadata only (capabilities, coverage, sync status, batch receipts) over
``openbb_snaptrade_cache`` as ``pdp_mirror_reader``. Never imports the
SnapTrade adapter or a network client (AST import-boundary tests), never
reads payloads or financial tables. See :mod:`.router` and :mod:`.service`.
"""

from .router import API_PREFIX, build_router, create_app
from .service import MirrorReadService, MirrorScope

__all__ = [
    "API_PREFIX",
    "MirrorReadService",
    "MirrorScope",
    "build_router",
    "create_app",
]

"""DB-only canonical read API over ``openbb_portfolio`` (#1560, FS-019).

Never imports the SnapTrade adapter, the FMP cache or any network client
(AST import-boundary test). See :mod:`.router` for the routes and
:mod:`.service` for ``cache_state`` and generation-bound pagination.
"""

from .router import API_PREFIX, build_router, create_app
from .service import ReadService

__all__ = ["API_PREFIX", "ReadService", "build_router", "create_app"]

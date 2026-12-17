"""Worker-only SnapTrade read adapter (FS-007, #1547).

Personal API key mode only (D1). Read-only: an explicit operation allowlist
rejects trade, cancel, modify, transfer, withdrawal, billable and arbitrary
requests before anything is signed or sent. Not an OpenBB provider; reader
and provider packages must never import this package.

The pinned SDK (``requirements-snaptrade-sdk.txt``) is not imported: signing
is implemented here with the standard library and checked against vectors
from that SDK.
"""

from .client import PortalSession, ReadResult, SnapTradeReadClient
from .credentials import PersonalApiKey
from .errors import (
    BillableOperationDenied,
    CapabilityDisabled,
    InvalidRequestParameter,
    OperationDenied,
    OperationNotAllowlisted,
    RedirectRefused,
    ResponseDecodeError,
    SnapTradeAdapterError,
    SnapTradeHTTPError,
    TradeOperationDenied,
    TransportError,
)
from .operations import (
    ALLOWLIST,
    CAPABILITIES,
    OFFICIAL_BASE_URL,
    Operation,
    PreparedRequest,
    match_request,
    prepare,
)
from .signing import compute_signature
from .transport import Transport, TransportResponse, UrllibTransport

__all__ = [
    "ALLOWLIST",
    "CAPABILITIES",
    "OFFICIAL_BASE_URL",
    "BillableOperationDenied",
    "CapabilityDisabled",
    "InvalidRequestParameter",
    "Operation",
    "OperationDenied",
    "OperationNotAllowlisted",
    "PersonalApiKey",
    "PortalSession",
    "PreparedRequest",
    "ReadResult",
    "RedirectRefused",
    "ResponseDecodeError",
    "SnapTradeAdapterError",
    "SnapTradeHTTPError",
    "SnapTradeReadClient",
    "TradeOperationDenied",
    "Transport",
    "TransportError",
    "TransportResponse",
    "UrllibTransport",
    "compute_signature",
    "match_request",
    "prepare",
]

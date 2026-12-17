"""Shared helpers for the SnapTrade read-adapter tests (#1547).

Everything is synthetic: canary credentials, a frozen clock and a recording
transport that never touches the network.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from portfolio_utils.snaptrade import (
    PersonalApiKey,
    SnapTradeReadClient,
    TransportResponse,
)

from .isolation import CANARY_SECRETS

CANARY_CLIENT_ID, CANARY_CONSUMER_KEY, CANARY_SIGNATURE = CANARY_SECRETS
# A second synthetic secret that is not in the shared fixture list.
SYNTHETIC_SECRET = "SYNTH-SECRET-7f3a9c-DO-NOT-LOG"  # noqa: S105  (synthetic)
FROZEN_TS = 1765000000
ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"
AUTH_ID = "00000000-0000-4000-8000-000000000101"


@dataclass
class RecordingTransport:
    """Injected transport: records every send and replays canned responses."""

    responses: list[TransportResponse] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> TransportResponse:
        """Record the call and return the next canned response."""
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        if self.responses:
            return self.responses.pop(0)
        return ok_json({})


def ok_json(payload: Any, status: int = 200, **headers: str) -> TransportResponse:
    """Build a JSON transport response."""
    return TransportResponse(
        status=status,
        headers={"Content-Type": "application/json", **headers},
        body=json.dumps(payload, default=str).encode("utf-8"),
    )


def make_client(
    transport: RecordingTransport | None = None,
    consumer_key: str = CANARY_CONSUMER_KEY,
    **kwargs: Any,
) -> tuple[SnapTradeReadClient, RecordingTransport]:
    """Return a client wired to a recording transport and a frozen clock."""
    transport = transport or RecordingTransport()
    client = SnapTradeReadClient(
        PersonalApiKey(client_id=CANARY_CLIENT_ID, consumer_key=consumer_key),
        transport=transport,
        clock=lambda: FROZEN_TS,
        **kwargs,
    )
    return client, transport

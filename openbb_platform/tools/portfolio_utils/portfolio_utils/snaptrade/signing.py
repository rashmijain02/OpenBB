"""SnapTrade request signing for API-key mode (#1547, PRD S17).

Independent implementation of the documented scheme, matching
``snaptrade_client.request_after_hook.compute_request_signature`` in the
pinned SDK (13.4.18):

* the request carries ``clientId`` and ``timestamp`` (Unix seconds) query
  parameters;
* the ``Signature`` header is ``base64(HMAC-SHA256(consumer_key, content))``
  where ``content`` is the compact, key-sorted JSON of
  ``{"content": <body or null>, "path": <url path>, "query": <raw query>}``.

The signature is computed over exactly the path and query string that is sent.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any


def signature_content(path: str, query: str, body: Any) -> str:
    """Return the canonical string that is signed."""
    content = None if body is None or body == {} else body
    return json.dumps(
        {"content": content, "path": path, "query": query},
        separators=(",", ":"),
        sort_keys=True,
    )


def compute_signature(path: str, query: str, body: Any, consumer_key: str) -> str:
    """Return the base64 HMAC-SHA256 ``Signature`` header value."""
    digest = hmac.new(
        consumer_key.encode("utf-8"),
        signature_content(path, query, body).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_body(body: Any) -> bytes:
    """Serialise a request body exactly as it is signed (compact, sorted)."""
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")

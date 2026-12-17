"""SnapTrade Personal API key credentials (D1, #1547).

Personal mode only: a client id and a consumer key. There is deliberately no
``user_id`` / ``user_secret`` field and no user-registration path (FR-003).
Values are held privately and never rendered by ``repr``/``str``/``format``.
Where the values come from (the operator secret store) is the caller's
concern; this module never reads environment variables or files.
"""

from __future__ import annotations

_REDACTED = "PersonalApiKey(client_id=<redacted>, consumer_key=<redacted>)"


class PersonalApiKey:
    """Personal API key pair. Immutable; never printable."""

    __slots__ = ("_client_id", "_consumer_key")
    _client_id: str
    _consumer_key: str

    def __init__(self, *, client_id: str, consumer_key: str) -> None:
        """Store the pair after checking both are non-empty strings."""
        for value in (client_id, consumer_key):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("PersonalApiKey needs a non-empty client id and key")
        object.__setattr__(self, "_client_id", client_id)
        object.__setattr__(self, "_consumer_key", consumer_key)

    def __setattr__(self, name: str, value: object) -> None:
        """Refuse mutation."""
        raise AttributeError("PersonalApiKey is immutable")

    def __repr__(self) -> str:
        """Return a redacted representation."""
        return _REDACTED

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        """Return a redacted representation for f-strings too."""
        return _REDACTED

    def __reduce__(self) -> tuple[object, ...]:
        """Refuse pickling so the key cannot be serialised by accident."""
        raise TypeError("PersonalApiKey cannot be pickled")

    @property
    def client_id(self) -> str:
        """Return the client id (sent as the ``clientId`` query parameter)."""
        return self._client_id

    def consumer_key(self) -> str:
        """Return the signing secret. A method, so it is never auto-dumped."""
        return self._consumer_key

"""Pure helpers shared by the normalizers (decimals, hashing, field access)."""

from __future__ import annotations

import decimal
import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation
from typing import Any

from .types import (
    MISSING,
    NORMALIZER_VERSION,
    Amount,
    FieldState,
    NormalizationError,
    ScaleSpec,
)

_PLAIN_DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?")
_CURRENCY = re.compile(r"[A-Z]{3}")
# ISO 4217 "no currency": syntactically valid but not a usable currency.
UNKNOWN_CURRENCIES = frozenset({"XXX"})


def parse_amount(raw: Any, spec: ScaleSpec, path: str) -> Amount:
    """Parse ``raw`` to an exact ``Amount``; reject float, overflow, excess scale."""
    scale, precision = spec.scale, spec.precision
    if raw is MISSING:
        return Amount(FieldState.ABSENT)
    if raw is None:
        return Amount(FieldState.NULL)
    if isinstance(raw, (bool, float)):
        raise NormalizationError(path, "decimal_must_not_be_float_or_bool")
    if isinstance(raw, int):
        raw = str(raw)
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise NormalizationError(path, "decimal_not_finite")
        value = raw
    elif isinstance(raw, str):
        if not _PLAIN_DECIMAL.fullmatch(raw):
            raise NormalizationError(path, "decimal_malformed")
        try:
            value = Decimal(raw)
        except InvalidOperation:  # pragma: no cover - regex already guards
            raise NormalizationError(path, "decimal_malformed") from None
    else:
        raise NormalizationError(path, "decimal_wrong_type")
    # Exact arithmetic: a context sized to the operand never rounds, so the
    # scale/overflow checks see every digit (the default 28-digit context
    # would round first and hide excess scale).
    digits = value.as_tuple().digits
    ctx = Context(
        prec=len(digits) + precision + 5,
        Emax=decimal.MAX_EMAX,
        Emin=decimal.MIN_EMIN,
    )
    norm = value.normalize(ctx)
    exponent = norm.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > scale:
        raise NormalizationError(path, "decimal_scale_exceeded")
    if norm != 0 and norm.adjusted() + 1 > precision - scale:
        raise NormalizationError(path, "decimal_overflow")
    quantum = Decimal(1).scaleb(-scale, ctx)
    value = norm.quantize(quantum, context=ctx)
    if value == 0:
        value = Decimal(0).quantize(quantum, context=ctx)  # no negative zero
    return Amount(FieldState.VALUE, value)


def get(mapping: Mapping[str, Any], key: str) -> Any:
    """``mapping[key]`` or ``MISSING`` when the key is omitted."""
    return mapping.get(key, MISSING)


def require_mapping(raw: Any, path: str) -> Mapping[str, Any]:
    """Return ``raw`` when it is a dict, else raise."""
    if not isinstance(raw, dict):
        raise NormalizationError(path, "expected_object")
    return raw


def require_str(raw: Any, path: str) -> str:
    """Return a non-empty string, else raise."""
    if not isinstance(raw, str) or not raw:
        raise NormalizationError(path, "expected_nonempty_string")
    return raw


def optional_str(raw: Any, path: str) -> str | None:
    """Return a string, or ``None`` for null/missing."""
    if raw is None or raw is MISSING:
        return None
    if not isinstance(raw, str):
        raise NormalizationError(path, "expected_string")
    return raw


def parse_as_of(raw: Any, path: str) -> datetime:
    """Parse a required ISO-8601 instant to an aware UTC datetime."""
    if not isinstance(raw, str):
        raise NormalizationError(path, "timestamp_required")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise NormalizationError(path, "timestamp_malformed") from None
    if parsed.tzinfo is None:
        raise NormalizationError(path, "timestamp_needs_timezone")
    return parsed.astimezone(timezone.utc)


def parse_currency(raw: Any, path: str) -> str:
    """Validate a 3-letter upper-case currency code."""
    if not isinstance(raw, str) or not _CURRENCY.fullmatch(raw):
        raise NormalizationError(path, "currency_malformed")
    return raw


def canon_amount(amount: Amount) -> list[str | None]:
    """Representation-independent form of an amount for hashing."""
    return [
        amount.state.value,
        None if amount.value is None else format(amount.value, "f"),
    ]


def content_hash(kind: str, payload: Any) -> str:
    """SHA-256 over normalizer version + kind + canonical JSON payload."""
    body = json.dumps(
        {"v": NORMALIZER_VERSION, "kind": kind, "data": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def canon_sort(items: list[Any]) -> list[Any]:
    """Deterministic order for canonical dicts."""
    return sorted(items, key=lambda x: json.dumps(x, sort_keys=True))

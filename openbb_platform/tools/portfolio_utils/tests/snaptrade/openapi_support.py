"""Validate payloads against the vendored SnapTrade OpenAPI snapshot (#1546).

The snapshot is OpenAPI 3.0; ``jsonschema`` speaks JSON Schema. The small
converter below maps the 3.0 dialect (``nullable``, boolean exclusive bounds)
onto Draft 7 so the *vendored spec itself* is the contract, with no
hand-copied schemas.
"""

from __future__ import annotations

import datetime as dt
import functools
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft7Validator, FormatChecker

SPEC_PATH = Path(__file__).resolve().parent / "fixtures" / "openapi" / "api.yaml"
_DROP = {"example", "examples", "discriminator", "xml", "externalDocs"}


def _convert(node: Any) -> Any:
    if isinstance(node, list):
        return [_convert(item) for item in node]
    if not isinstance(node, dict):
        return node
    nullable = node.get("nullable") is True
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROP or key == "nullable":
            continue
        if key in ("exclusiveMinimum", "exclusiveMaximum") and isinstance(value, bool):
            continue
        if key in ("properties", "patternProperties"):
            out[key] = {name: _convert(sub) for name, sub in value.items()}
        else:
            out[key] = _convert(value)
    if nullable:
        return {"anyOf": [out, {"type": "null"}]}
    return out


@functools.lru_cache(maxsize=1)
def load_spec() -> dict[str, Any]:
    """Return the parsed vendored OpenAPI document."""
    with SPEC_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)  # type: ignore[no-any-return]


@functools.lru_cache(maxsize=1)
def _components() -> dict[str, Any]:
    return _convert(load_spec()["components"])  # type: ignore[no-any-return]


def _is_decimal(value: object) -> bool:
    if not isinstance(value, str):
        return True
    try:
        return Decimal(value).is_finite()
    except InvalidOperation:
        return False


def _is_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True
    try:
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _is_date(value: object) -> bool:
    if not isinstance(value, str):
        return True
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_uuid(value: object) -> bool:
    import uuid

    if not isinstance(value, str):
        return True
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def format_checker() -> FormatChecker:
    """Strict checker for the formats the spec uses on money/time/id fields."""
    checker = FormatChecker(formats=())
    checker.checks("decimal")(_is_decimal)
    checker.checks("date-time")(_is_date_time)
    checker.checks("date")(_is_date)
    checker.checks("uuid")(_is_uuid)
    return checker


def validator_for(schema: str | dict[str, Any]) -> Draft7Validator:
    """Return a validator for a component name or an inline schema.

    An inline schema may ``$ref`` ``#/components/schemas/<Name>``.
    """
    body: dict[str, Any] = (
        {"$ref": f"#/components/schemas/{schema}"}
        if isinstance(schema, str)
        else _convert(schema)
    )
    body = {**body, "components": _components()}
    return Draft7Validator(body, format_checker=format_checker())

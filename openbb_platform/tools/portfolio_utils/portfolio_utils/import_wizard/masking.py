"""Shared account-label masking (#1493 AC-02, mirrors #1492 AC-01).

A label may carry at most the last four numerals of an account number. Numerals
are counted over the WHOLE label, so separators (``1234-5678-9012``,
``123 456 789``) cannot hide a number. An unsafe label is replaced by
``Account (****NNNN)``.

It also holds the other account-number helpers that used to be copied per
module (#1530): :func:`mask_account_number` (Fidelity extraction),
:func:`mask_label_in_place` (PM bucket labels), :func:`last4_digits` and
:func:`masked_last4`.
"""

from __future__ import annotations

import re

MAX_LABEL_DIGITS = 4
_DIGIT = re.compile(r"\d")
_NON_DIGIT = re.compile(r"\D")
_MASKED_LAST4 = re.compile(r"\*+(\d{4})(?!\d)")


def digit_count(label: str) -> int:
    """Total number of numerals in ``label`` (separators ignored)."""
    return len(_DIGIT.findall(label or ""))


def is_masked_ok(label: str) -> bool:
    """Return True when ``label`` carries at most 4 numerals in total."""
    return digit_count(label) <= MAX_LABEL_DIGITS


def mask_label(label: str) -> str:
    """``label`` unchanged when masked, else ``Account (****NNNN)`` (last 4)."""
    if is_masked_ok(label):
        return label
    nums = "".join(_DIGIT.findall(label))
    return f"Account (****{nums[-4:]})"


def mask_label_in_place(text: str | None) -> str | None:
    """Mask a label that carries more than 4 digits, keeping its other text.

    Digits are counted across the WHOLE label after removing separators, so
    ``4111-1111-1111-1111``, ``1234 5678`` and ``1.234.567`` are all masked:
    the span from the first to the last digit becomes ``****NNNN``.
    """
    if text is None:
        return None
    digits = _DIGIT.findall(text)
    if len(digits) <= MAX_LABEL_DIGITS:
        return text
    spans = [m.start() for m in _DIGIT.finditer(text)]
    head = text[: spans[0]].rstrip("*")
    return f"{head}****{''.join(digits[-4:])}{text[spans[-1] + 1 :]}"


def mask_account_number(val: str) -> str:
    """Mask a brokerage account number, keeping only the last 4 digits.

    Privacy: real account identifiers must never be propagated into rows,
    CSV/parquet artifacts, or anything that could land in version control.
    We mask at extraction time so downstream consumers can only ever see the
    masked form. e.g. ``Z12345678`` -> ``****5678``. Empty/short values are
    returned fully masked.
    """
    if not val:
        return ""
    digits = _NON_DIGIT.sub("", val)
    if len(digits) <= 4:
        return "****"
    return "****" + digits[-4:]


def last4_digits(label: str) -> str:
    """Last 4 numerals of ``label`` (separators ignored), or ``""`` if fewer."""
    digits = _NON_DIGIT.sub("", label or "")
    return digits[-4:] if len(digits) >= 4 else ""


def masked_last4(text: str) -> str:
    """The ``NNNN`` of a masked ``****NNNN`` token in ``text``, or ``""``."""
    found = _MASKED_LAST4.search(text or "")
    return found.group(1) if found else ""

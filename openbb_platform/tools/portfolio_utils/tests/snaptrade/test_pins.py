"""The SDK pin and vendored OpenAPI snapshot stay reviewable (#1546)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import datetime as dt
import hashlib
import re
from pathlib import Path

from .openapi_support import SPEC_PATH

PACKAGE_DIR = Path(__file__).resolve().parents[2]
REQUIREMENTS = (
    PACKAGE_DIR / "portfolio_utils" / "snaptrade" / "requirements-snaptrade-sdk.txt"
)
MIN_AGE_DAYS = 14


def _pin_text() -> str:
    return REQUIREMENTS.read_text(encoding="utf-8")


def test_sdk_is_pinned_exactly_with_hashes() -> None:
    text = _pin_text()
    assert re.search(r"^snaptrade-python-sdk==\d+\.\d+\.\d+ \\$", text, re.M)
    hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", text)
    assert len(hashes) >= 1 and len(set(hashes)) == len(hashes)


def test_sdk_release_is_at_least_two_weeks_old_when_pinned() -> None:
    text = _pin_text()
    uploaded = dt.date.fromisoformat(re.search(r"upload-date: (\S+)", text)[1])  # type: ignore[index]
    pinned = dt.date.fromisoformat(re.search(r"pinned-on: (\S+)", text)[1])  # type: ignore[index]
    assert (pinned - uploaded).days >= MIN_AGE_DAYS


def test_sdk_is_not_a_hard_dependency_of_the_package() -> None:
    pyproject = (PACKAGE_DIR / "pyproject.toml").read_text(encoding="utf-8")
    assert "snaptrade" not in pyproject.lower()


def test_vendored_spec_matches_recorded_hash() -> None:
    readme = (SPEC_PATH.parent / "README.md").read_text(encoding="utf-8")
    recorded = re.search(r"SHA-256 \(LF line endings\) \| `([0-9a-f]{64})`", readme)
    assert recorded
    data = SPEC_PATH.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(data).hexdigest() == recorded[1]
    assert re.search(r"Source commit \| `[0-9a-f]{40}`", readme)

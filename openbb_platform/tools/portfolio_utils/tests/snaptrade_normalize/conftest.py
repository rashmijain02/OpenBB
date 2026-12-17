"""Reuse the FS-006 offline isolation and fixture helpers for normalizer tests (#1546)."""

import pytest

from ..snaptrade.isolation import (  # noqa: F401
    isolated_network_and_db,
    load_fixture,
    load_manifest,
)


@pytest.fixture(autouse=True)
def _offline(request):
    """Apply socket block + temp HOME + dead DB to every test in this folder."""
    request.getfixturevalue("isolated_network_and_db")


@pytest.fixture
def fixture_loader():
    """Return the ``load_fixture`` helper."""
    return load_fixture


@pytest.fixture
def fixture_manifest():
    """Return the parsed fixture manifest."""
    return load_manifest()

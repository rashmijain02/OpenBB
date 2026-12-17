"""Autouse offline isolation for every SnapTrade test (#1546)."""

import pytest

from .isolation import (  # noqa: F401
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

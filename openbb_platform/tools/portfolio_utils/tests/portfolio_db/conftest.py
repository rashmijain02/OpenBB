"""Reuse the FS-006 offline isolation for canonical-DB tests (#1546)."""

import pytest

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401


@pytest.fixture(autouse=True)
def _offline(request):
    """Apply socket block + temp HOME + dead DB to every test in this folder."""
    request.getfixturevalue("isolated_network_and_db")

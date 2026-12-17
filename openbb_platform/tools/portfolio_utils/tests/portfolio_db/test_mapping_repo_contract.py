"""Run the mapping repository contract against the in-memory repository (#1611).

The same suite runs against MySQL in ``test_mapping_repo_live.py``.
"""

# ruff: noqa: D101,D102,D103
# pylint: disable=redefined-outer-name

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import mapping as m

from .mapping_contract import MappingRepositoryContract, World, uid


@pytest.fixture
def world() -> World:
    return World(
        repo=m.InMemoryMappingRepository(),
        owner=uid(),
        other_owner=uid(),
        household=uid(),
        other_household=uid(),
        binding=uid(),
        other_binding=uid(),
    )


class TestInMemoryMappingRepository(MappingRepositoryContract):
    """In-memory repository honours the contract."""

"""FS-028 (#1569): legacy compat projection views (dry-run migration), SQL-text tests.

The views' behaviour over real generations is checked by the live test.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import (
    migrate_compat as mc,
    migrate_publication as mp,
)

quiet = lambda _s: None  # noqa: E731
DDL = {t.name: t.ddl for t in mc.MIGRATION.tables}


def test_two_views_in_dependency_order():
    assert [t.name for t in mc.MIGRATION.tables] == [
        "compat_portfolio_positions",
        "compat_portfolio_basket",
    ]
    for ddl in DDL.values():
        assert ddl.startswith("CREATE OR REPLACE SQL SECURITY INVOKER VIEW ")


def test_requires_publication_and_targets_portfolio_only():
    assert mc.MIGRATION.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)
    assert mc.MIGRATION.database == "openbb_portfolio"
    for refused in (
        "openbb_fmp_cache_test",
        "openbb_fmp_cache",
        "openbb_snaptrade_cache",
    ):
        lines: list[str] = []
        assert (
            mc.run(["--database", refused, "--apply", "--yes"], out=lines.append) == 2
        )
        assert all("CREATE" not in ln for ln in lines)


def test_dry_run_is_default_and_never_connects():
    lines: list[str] = []

    def boom(_db):
        raise AssertionError("dry run connected")

    assert mc.run([], connect=boom, out=lines.append) == 0
    assert lines[-1].startswith("dry run")


def test_positions_view_selects_only_the_effective_generation():
    ddl = DDL["compat_portfolio_positions"]
    assert "g.effective_marker = 1" in ddl
    assert "g.resource = 'positions'" in ddl
    # owner-scoped joins, never across owners
    for alias in ("s", "p", "a", "i"):
        assert re.search(rf"\b{alias}\.owner_id = [gp]\.owner_id", ddl), alias


def test_no_rounding_casting_or_null_coercion():
    for ddl in DDL.values():
        upper = ddl.upper()
        for bad in ("ROUND(", "TRUNCATE(", "FLOAT", "DOUBLE", "CAST(", "IFNULL(", "/"):
            assert bad not in upper, bad
        # COALESCE only for the account label (legacy_label or masked_label)
        assert upper.count("COALESCE(") <= 1


def test_position_key_is_exact_not_float_rounded():
    ddl = DDL["compat_portfolio_positions"]
    m = re.search(r"CONCAT\((.*?)\)\s+AS position_key", ddl, re.S)
    assert m and "quantity" not in m.group(1) and "units" not in m.group(1)
    assert "position_discriminator" in m.group(1)


def test_states_are_exposed_next_to_values():
    ddl = DDL["compat_portfolio_positions"]
    for col in ("quantity", "current_value", "avg_cost_basis", "cost_basis_total"):
        assert f"AS {col}_state" in ddl or f"{col}_state" in ddl


def test_basket_reads_the_positions_view_and_keeps_unknowns_unknown():
    ddl = DDL["compat_portfolio_basket"]
    assert "FROM compat_portfolio_positions" in ddl
    assert "GROUP BY owner_id, instrument_id, currency" in ddl  # no cross-currency sum
    for col in ("total_quantity", "total_cost_basis", "total_current_value"):
        expr = re.search(rf"CASE WHEN ([^\n]*?) END AS {col}\b", ddl)
        assert expr and "<> 'value'" in expr.group(1), col
    assert "mixed_as_of" in ddl


def test_grants_reader_on_views_and_publisher_on_policy_epochs():
    text = mc.table_grants_sql()
    assert "GRANT SELECT ON openbb_portfolio.policy_epochs TO 'pdp_publisher';" in text
    for view in ("compat_portfolio_positions", "compat_portfolio_basket"):
        assert f"GRANT SELECT ON openbb_portfolio.{view} TO 'pdp_reader';" in text
    full = mc.grants_sql()
    assert "DELETE" not in full and "GRANT OPTION" not in full and "*.*" not in full
    assert "openbb_fmp_cache" not in full and "pdp_sync_writer" not in full


@pytest.mark.parametrize("phase", ["roles", "tables"])
def test_emit_grants_cli(phase):
    lines: list[str] = []
    assert mc.run([f"--emit-grants={phase}"], out=lines.append) == 0
    assert lines

"""FS-012b read-only compat views: DDL text, dry run, refusals (#1553)."""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

import pytest
from portfolio_utils.portfolio_db import migrate_compat_views as mv


def test_dry_run_prints_ddl_and_never_connects():
    out: list[str] = []

    def boom(_db):
        raise AssertionError("dry run must not connect")

    assert mv.run(["--legacy-schema", "legacy_src"], connect=boom, out=out.append) == 0
    text = "\n".join(out)
    for name in mv.view_names():
        assert f"VIEW {name} AS" in text
    assert "dry run" in text


def test_views_are_read_only_definer_views_without_select_star():
    for table in build_tables():
        assert table.ddl.startswith("CREATE DEFINER")
        assert "SQL SECURITY DEFINER" in table.ddl
        assert "SELECT *" not in table.ddl.upper()
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP)\b", table.ddl, re.I)


def build_tables():
    return mv.build_migration("legacy_src").tables


def test_legacy_views_hide_provenance_and_point_at_parameter_schema():
    ddl = {t.name: t.ddl for t in build_tables()}
    for name, (table, _, _) in mv.LEGACY_VIEW_COLUMNS.items():
        assert f"FROM `legacy_src`.`{table}`" in ddl[name]
        for hidden in ("source_file_sha256", "source_line", "import_receipt_id"):
            assert hidden not in ddl[name]


def test_publisher_owned_views_are_not_created_here():
    names = set(mv.view_names())
    assert names == {
        "legacy_equity_grants",
        "legacy_equity_vests",
        "legacy_bank_transactions",
    }
    assert not {t.name for t in build_tables()} & {
        "compat_portfolio_positions",
        "compat_portfolio_basket",
    }


def test_schema_name_is_validated_and_required():
    out: list[str] = []
    assert mv.run([], out=out.append) == 2
    assert mv.run(["--legacy-schema", "a;b"], out=out.append) == 2
    with pytest.raises(ValueError):
        mv.build_migration("a`b")
    assert (
        mv.run(
            ["--legacy-schema", "s", "--database", "openbb_fmp_cache_test"],
            out=out.append,
        )
        == 2
    )


def test_grants_text_only_selects_and_requires_publication():
    mig = mv.build_migration("legacy_src")
    text = mig.grants() + mig.table_grants()  # type: ignore[misc]
    assert "ACCOUNT LOCK" in text
    for line in text.splitlines():
        if line.startswith("GRANT"):
            assert re.match(
                r"GRANT (SELECT|CREATE VIEW|SET_ANY_DEFINER|CREATE, SELECT)", line
            )
    assert ("portfolio_core", "1") in mig.requires


def test_view_creator_and_definer_grants_are_minimal():
    mig = mv.build_migration("legacy_src")
    text = mig.grants()  # type: ignore[misc]
    assert "GRANT CREATE VIEW ON openbb_portfolio.* TO 'pdp_view_creator'" in text
    assert "SET_ANY_DEFINER ON *.* TO 'pdp_view_creator'" in text  # documented need
    grant_lines = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert not [ln for ln in grant_lines if re.search(r"DROP|DELETE|UPDATE|ALL", ln)]
    assert "TO 'pdp_migrator'" not in text
    for name, (table, _, cols) in mv.LEGACY_VIEW_COLUMNS.items():
        col_list = ", ".join(f"`{c}`" for c in cols)
        assert f"GRANT SELECT ({col_list}) ON `legacy_src`.{table} TO" in text
    assert all(t.guard is not None for t in mig.tables)  # CREATE VIEW only once


def test_definer_gets_only_legacy_column_grants():
    text = mv.build_migration("legacy_src").grants()  # type: ignore[misc]
    definer = [
        ln
        for ln in text.splitlines()
        if ln.endswith("'pdp_view_definer'@'localhost';") and ln.startswith("GRANT")
    ]
    assert definer and all("`legacy_src`" in ln for ln in definer)
    assert "openbb_portfolio.* TO 'pdp_view_definer'" not in text

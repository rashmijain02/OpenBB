"""FS-013 (#1554, PRD 15.4): prune jobs can never target brokerage schemas."""

# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import ast
import os
import time
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import prune_exports
from portfolio_utils.snaptrade_cache.retention import (
    BROKERAGE_SCHEMAS,
    is_brokerage_schema,
    refuse_brokerage_schema,
)

OPENBB_PLATFORM = Path(__file__).resolve().parents[4]


def test_brokerage_schemas_are_the_mirror_and_canonical_db():
    assert {"openbb_snaptrade_cache", "openbb_portfolio"} == BROKERAGE_SCHEMAS


@pytest.mark.parametrize(
    "name", ["openbb_snaptrade_cache", "OPENBB_PORTFOLIO", " `openbb_portfolio` "]
)
def test_refuse_brokerage_schema(name):
    assert is_brokerage_schema(name)
    with pytest.raises(ValueError, match="never pruned"):
        refuse_brokerage_schema(name, "test prune")


@pytest.mark.parametrize(
    "name", ["openbb_fmp_cache_test", "openbb_fmp_cache", "", None]
)
def test_other_schemas_pass(name):
    refuse_brokerage_schema(name, "test prune")


def test_fmp_cached_keeps_the_same_protected_set():
    """``openbb_fmp_cached`` cannot import this package: compare its literal."""
    path = OPENBB_PLATFORM / "providers/fmp_cached/openbb_fmp_cached/utils/database.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and "BROKERAGE_SCHEMAS" in [
            t.id
            for t in getattr(node, "targets", [getattr(node, "target", None)])
            if isinstance(t, ast.Name)
        ]:
            call = node.value
            assert isinstance(call, ast.Call) and isinstance(call.args[0], ast.Set)
            found = {elt.value for elt in call.args[0].elts}
    assert found == set(BROKERAGE_SCHEMAS)


def _old_export(root: Path) -> Path:
    folder = root / "exports"
    folder.mkdir(parents=True)
    path = folder / ("a" * 64 + ".csv")
    path.write_text("x", encoding="utf-8")
    old = time.time() - 90 * 86400
    os.utime(path, (old, old))
    return path


@pytest.mark.parametrize("schema", sorted(BROKERAGE_SCHEMAS))
def test_prune_exports_refuses_a_brokerage_database(tmp_path, monkeypatch, schema):
    export = _old_export(tmp_path)
    monkeypatch.setenv("IMPORT_WIZARD_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("IMPORT_WIZARD_PUBLISH_TARGET", "mysql")
    monkeypatch.setenv("IMPORT_WIZARD_MYSQL_DATABASE", schema)

    def no_target(_root):
        raise AssertionError("no connection may be built for a brokerage schema")

    monkeypatch.setattr(prune_exports, "build_target", no_target)

    assert prune_exports.main([]) == 2
    assert export.exists(), "nothing is deleted when the target is refused"


def test_prune_exports_still_runs_for_its_own_database(tmp_path, monkeypatch):
    export = _old_export(tmp_path)
    monkeypatch.setenv("IMPORT_WIZARD_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("IMPORT_WIZARD_PUBLISH_TARGET", "mysql")
    monkeypatch.setenv("IMPORT_WIZARD_MYSQL_DATABASE", "openbb_fmp_cache_test")
    monkeypatch.setattr(prune_exports, "build_target", lambda _root: None)

    assert prune_exports.main(["--dry-run"]) == 0
    assert export.exists()

"""Connector guards migration (#1630): locked secret_ref trigger and grants."""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

from portfolio_utils.portfolio_db import (
    connector_control as cc,
    migrate_connector_guards as mcg,
    migrate_core as mc,
)

quiet = lambda _s: None  # noqa: E731


def _grants(phase: str) -> str:
    lines: list[str] = []
    assert mcg.run([f"--emit-grants={phase}"], out=lines.append) == 0
    return "\n".join(lines)


def test_runs_after_core_and_targets_the_portfolio_schema():
    m = mcg.MIGRATION
    assert m.requires == ((mc.MIGRATION_NAME, mc.MIGRATION_VERSION),)
    assert m.database == "openbb_portfolio"
    assert (m.name, m.version) == ("portfolio_connector_guards", "1")


def test_one_guarded_before_update_trigger_on_connector_bindings():
    (trg,) = mcg.MIGRATION.tables
    assert trg.name == "trg_connector_bindings_bu"
    assert trg.ddl.startswith(
        "CREATE TRIGGER trg_connector_bindings_bu BEFORE UPDATE ON "
        "connector_bindings FOR EACH ROW"
    )
    sql, params = trg.guard
    assert "information_schema.TRIGGERS" in sql
    assert params == ("trg_connector_bindings_bu",)


def test_trigger_refuses_resetting_a_locked_ref_to_the_ref_it_locked():
    (trg,) = mcg.MIGRATION.tables
    prefix = cc.LOCKED_SECRET_PREFIX
    assert f"LEFT(OLD.secret_ref, {len(prefix)}) = '{prefix}'" in trg.ddl
    assert f"SUBSTRING(OLD.secret_ref, {len(prefix) + 1})" in trg.ddl
    assert "NEW.secret_ref = " in trg.ddl
    assert "SIGNAL SQLSTATE '45000'" in trg.ddl
    # the app locks old[:64], so a >64-char original is matched on its prefix
    assert "LEFT(NEW.secret_ref, 64)" in trg.ddl
    # value-free message
    assert "OLD.secret_ref)" not in trg.ddl.split("MESSAGE_TEXT")[1]


def test_phase1_creates_only_the_two_roles():
    text = _grants("roles")
    assert "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_publisher';" in text
    assert "GRANT" not in text


def test_phase2_grants_are_column_level_and_least_privilege():
    text = _grants("tables")
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert grants == [
        "GRANT SELECT (secret_ref) ON openbb_portfolio.connector_bindings "
        "TO 'pdp_migrator';",
        "GRANT SELECT (owner_id, account_id, source_kind, link_state, "
        "active_marker) ON openbb_portfolio.account_source_links "
        "TO 'pdp_publisher';",
    ]
    for word in ("UPDATE", "INSERT", "DELETE", "*.*", "GRANT OPTION", "ALL"):
        assert word not in " ".join(grants)


def test_publisher_grant_covers_every_column_the_fence_reads():
    from portfolio_utils.portfolio_db.publish import snapshots as sp

    sql = sp.SQL_SOURCE_LINK_KINDS
    for col in mcg.PUBLISHER_LINK_COLUMNS:
        assert col in sql
    assert "SELECT source_kind FROM account_source_links" in sql
    assert sql.endswith("FOR SHARE")


def test_dry_run_is_default_and_never_connects():
    lines: list[str] = []

    def boom(_db):
        raise AssertionError("dry run must not connect")

    assert mcg.run([], connect=boom, out=lines.append) == 0
    assert any("CREATE TRIGGER trg_connector_bindings_bu" in ln for ln in lines)
    assert lines[-1].startswith("dry run: nothing executed")


def test_refuses_other_databases():
    lines: list[str] = []
    assert mcg.run(["--database", "openbb_fmp_cache_test"], out=lines.append) == 2

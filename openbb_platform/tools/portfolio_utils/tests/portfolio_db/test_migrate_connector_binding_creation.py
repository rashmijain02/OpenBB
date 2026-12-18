"""Binding creation guard (#1710, G-7): one binding per owner and provider.

Offline checks of ``migrate_connector_binding_creation``: the unique key, the
``trg_connector_bindings_bi_v2`` rules (state, ``secret_ref`` pattern, second
row, locked ref), the trigger swap order, the preflight, the grants and the
demo seeder. The live behaviour is ``test_connector_binding_creation_live.py``.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re
from types import SimpleNamespace

from portfolio_utils.portfolio_db import (
    connector_control as cc,
    demo_seed as ds,
    migrate_activity_lifecycle as mal,
    migrate_connector_binding_creation as mbc,
    migrate_connector_guards as mcg,
    migrate_generation_intervals as mgi,
)


def _grants(phase: str) -> str:
    lines: list[str] = []
    assert mbc.run([f"--emit-grants={phase}"], out=lines.append) == 0
    return "\n".join(lines)


def _by_name():
    return {t.name: t for t in mbc.MIGRATION.tables}


def test_runs_after_the_connector_guards():
    m = mbc.MIGRATION
    assert m.requires == ((mcg.MIGRATION_NAME, mcg.MIGRATION_VERSION),)
    assert m.database == "openbb_portfolio"
    assert (m.name, m.version) == ("portfolio_connector_binding_creation", "1")


def test_key_first_then_v2_then_the_old_trigger_is_dropped():
    names = [t.name for t in mbc.MIGRATION.tables]
    assert names == [
        "connector_bindings.uq_connector_bindings_owner_provider",
        "trg_connector_bindings_bi_v2",
        "drop trg_connector_bindings_bi",
    ]
    drop = _by_name()["drop trg_connector_bindings_bi"]
    assert drop.ddl == "DROP TRIGGER IF EXISTS trg_connector_bindings_bi"
    assert drop.guard is None  # idempotent by IF EXISTS


def test_unique_key_on_owner_and_provider_is_guarded():
    key = _by_name()["connector_bindings.uq_connector_bindings_owner_provider"]
    assert key.ddl == (
        "ALTER TABLE connector_bindings ADD UNIQUE KEY "
        "uq_connector_bindings_owner_provider (owner_id, provider)"
    )
    sql, params = key.guard
    assert "information_schema.STATISTICS" in sql
    assert params == ("connector_bindings", "uq_connector_bindings_owner_provider")


def test_preflight_refuses_existing_duplicate_bindings():
    (check,) = mbc.MIGRATION.checks
    assert check.code == "duplicate_owner_provider_bindings"
    assert "GROUP BY owner_id, provider HAVING COUNT(*) > 1" in check.sql
    # reads only the columns the migrator holds from migrate_connector_guards
    assert "secret_ref" not in check.sql and "state" not in check.sql


def test_v2_trigger_is_a_guarded_before_insert_trigger():
    trg = _by_name()["trg_connector_bindings_bi_v2"]
    assert trg.ddl.startswith(
        "CREATE TRIGGER trg_connector_bindings_bi_v2 BEFORE INSERT ON "
        "connector_bindings FOR EACH ROW"
    )
    assert trg.guard[1] == ("trg_connector_bindings_bi_v2",)


def test_v2_refuses_any_initial_state_but_consent_required():
    ddl = _by_name()["trg_connector_bindings_bi_v2"].ddl
    # NULL-safe: an explicit NULL state is refused too
    assert "NOT (NEW.state <=> 'consent_required')" in ddl


def test_v2_refuses_a_secret_ref_outside_the_anchored_pattern():
    ddl = _by_name()["trg_connector_bindings_bi_v2"].ddl
    # \z, not $ (MySQL's $ matches before a trailing newline); doubled for the
    # SQL string literal; 'c': case-sensitive, so ICU case folding cannot let
    # a non-ASCII letter (KELVIN SIGN) match [A-Za-z]; NULL-safe
    assert (
        "NOT (REGEXP_LIKE(NEW.secret_ref, '^[A-Za-z0-9._-]{1,64}\\\\z', 'c') <=> 1)"
        in ddl
    )
    assert "$'" not in ddl


def test_v2_refuses_a_second_row_for_the_owner_and_provider_in_any_state():
    ddl = _by_name()["trg_connector_bindings_bi_v2"].ddl
    assert (
        "IF EXISTS (SELECT 1 FROM connector_bindings WHERE owner_id = NEW.owner_id "
        "AND provider = NEW.provider) THEN"
    ) in ddl
    assert "state" not in ddl.split("IF EXISTS")[1].split("THEN")[0]


def test_v2_keeps_the_locked_ref_rule_of_the_trigger_it_replaces():
    ddl = _by_name()["trg_connector_bindings_bi_v2"].ddl
    assert mcg._INSERT_RULE in ddl  # pylint: disable=protected-access


def test_v2_messages_are_fixed_and_value_free():
    ddl = _by_name()["trg_connector_bindings_bi_v2"].ddl
    messages = re.findall(r"MESSAGE_TEXT = '([^']*)'", ddl)
    assert len(messages) == 4
    for msg in messages:
        assert "NEW." not in msg and "secret" not in msg.replace("secret_ref", "")


def test_sql_pattern_matches_the_control_plane_pattern():
    assert mbc.SECRET_REF_SQL_PATTERN == "^" + cc.SECRET_REF_PATTERN + "\\z"


def test_phase1_grants_the_definer_every_column_the_trigger_reads():
    text = _grants("roles")
    grants = [ln for ln in text.splitlines() if ln.startswith("GRANT")]
    assert grants == [
        "GRANT SELECT (owner_id, provider, secret_ref, state) ON "
        "openbb_portfolio.connector_bindings TO 'pdp_migrator';"
    ]
    assert "CREATE ROLE IF NOT EXISTS 'pdp_migrator';" in text
    for word in ("UPDATE", "INSERT", "DELETE", "*.*", "GRANT OPTION", "ALL"):
        assert word not in " ".join(grants)


def test_no_phase2_grants():
    assert mbc.MIGRATION.table_grants is None


def test_post_backfill_revokes_never_touch_connector_bindings():
    for text in (mal.post_backfill_revokes_sql(), mgi.post_backfill_revokes_sql()):
        assert "connector_bindings" not in text


def test_dry_run_is_default_and_never_connects():
    lines: list[str] = []

    def boom(_db):
        raise AssertionError("dry run must not connect")

    assert mbc.run([], connect=boom, out=lines.append) == 0
    text = "\n".join(lines)
    assert "CREATE TRIGGER trg_connector_bindings_bi_v2" in text
    assert "duplicate_owner_provider_bindings" in text
    assert lines[-1].startswith("dry run: nothing executed")


def test_refuses_other_databases():
    assert mbc.run(["--database", "openbb_fmp_cache_test"], out=lambda _s: None) == 2


def test_demo_seeder_applies_it_right_after_the_connector_guards():
    names = [m.name for m in ds._portfolio_migrations()]  # pylint: disable=W0212
    i = names.index(mcg.MIGRATION_NAME)
    assert names[i + 1] == mbc.MIGRATION_NAME


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def cursor(self):
        return self

    def execute(self, sql, args=None):
        self.calls.append((sql, tuple(args or ())))

    def commit(self):
        pass


def test_demo_seeder_binding_satisfies_the_v2_rules():
    conn = _Recorder()
    fake = SimpleNamespace(_with=lambda write: write(conn))
    for slug in ("a", "b"):
        owner = ds.Owner(id=f"owner-{slug}", household="h")
        ds.Seeder._binding(fake, owner, slug)  # pylint: disable=protected-access
    assert len(conn.calls) == 2
    for sql, args in conn.calls:
        assert "INSERT INTO connector_bindings" in sql
        assert sql.rstrip().endswith("'snaptrade',%s,'consent_required')")
        assert re.fullmatch(cc.SECRET_REF_PATTERN, args[-1])
    # one binding per owner and provider
    assert len({args[1] for _, args in conn.calls}) == 2

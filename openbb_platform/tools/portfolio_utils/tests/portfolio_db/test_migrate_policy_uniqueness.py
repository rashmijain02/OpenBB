"""``approval_policies`` uniqueness includes ``mode`` (#1618): DDL, guard, order."""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_policy_uniqueness as mpu,
    migrate_publication as mp,
)

quiet = lambda _s: None  # noqa: E731
NEW_KEY = "(owner_id, account_scope, resource, mode, effective_from)"


def test_one_atomic_alter_swaps_the_key_for_one_with_mode():
    (step,) = mpu.MIGRATION.tables
    assert step.ddl == (
        "ALTER TABLE approval_policies DROP INDEX uq_approval_policies, "
        f"ADD UNIQUE KEY uq_approval_policies {NEW_KEY}"
    )


def test_publication_still_creates_the_old_key_this_migration_widens():
    ddl = {t.name: t.ddl for t in mp.MIGRATION.tables}["approval_policies"]
    assert (
        "UNIQUE KEY uq_approval_policies "
        "(owner_id, account_scope, resource, effective_from)"
    ) in ddl


def test_guard_skips_only_when_the_key_already_has_mode():
    (step,) = mpu.MIGRATION.tables
    sql, params = step.guard
    assert "information_schema.STATISTICS" in sql
    assert "TABLE_SCHEMA = DATABASE()" in sql
    assert params == ("approval_policies", "uq_approval_policies", "mode")
    for col in ("TABLE_NAME", "INDEX_NAME", "COLUMN_NAME"):
        assert f"{col} = %s" in sql


def test_runs_after_publication_and_targets_the_portfolio_schema():
    m = mpu.MIGRATION
    assert m.requires == ((mp.MIGRATION_NAME, mp.MIGRATION_VERSION),)
    assert m.database == "openbb_portfolio"
    assert (m.name, m.version) == ("portfolio_policy_uniqueness", "1")


def test_no_grant_changes():
    lines: list[str] = []
    assert mpu.run(["--emit-grants"], out=lines.append) == 0
    text = "\n".join(lines)
    assert "GRANT" not in text and "REVOKE" not in text


def test_dry_run_is_default_and_never_connects():
    lines: list[str] = []

    def boom(_db):
        raise AssertionError("dry run must not connect")

    assert mpu.run([], connect=boom, out=lines.append) == 0
    assert any("ADD UNIQUE KEY uq_approval_policies" in ln for ln in lines)
    assert lines[-1].startswith("dry run: nothing executed")


class _Cur:
    def __init__(self, state: dict) -> None:
        self.state = state
        self._row = None

    def execute(self, sql, params=None):
        self.state["sql"].append(sql)
        if sql == "SELECT DATABASE()":
            self._row = ("openbb_portfolio",)
        elif sql.startswith("SELECT 1 FROM schema_migrations"):
            self._row = (1,) if params in self.state["versions"] else None
        elif "information_schema.STATISTICS" in sql:
            self._row = (1,) if self.state["has_mode"] else None
        else:
            self._row = None

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, state: dict) -> None:
        self.state = state

    def cursor(self):
        return _Cur(self.state)

    def commit(self):
        self.state["committed"] = True

    def close(self):
        pass


def _apply(has_mode: bool, versions: set) -> dict:
    state = {"sql": [], "versions": versions, "has_mode": has_mode}
    code = mpu.run(["--apply", "--yes"], connect=lambda _d: _Conn(state), out=quiet)
    state["code"] = code
    return state


PUB = (mp.MIGRATION_NAME, mp.MIGRATION_VERSION)


def test_apply_alters_when_the_key_lacks_mode():
    state = _apply(False, {PUB})
    assert state["code"] == 0
    assert [s for s in state["sql"] if s.startswith("ALTER TABLE")] == [
        mpu.MIGRATION.tables[0].ddl
    ]
    assert state["committed"]


def test_apply_skips_the_alter_when_the_key_already_has_mode():
    state = _apply(True, {PUB})
    assert state["code"] == 0
    assert not [s for s in state["sql"] if s.startswith("ALTER TABLE")]


def test_apply_refuses_before_publication():
    state = _apply(False, set())
    assert state["code"] == 2
    assert not [s for s in state["sql"] if s.startswith("ALTER TABLE")]


def test_module_uses_the_shared_runner():
    assert mpu.run.__module__ == mpu.__name__
    assert isinstance(mpu.MIGRATION, _migrate.Migration)

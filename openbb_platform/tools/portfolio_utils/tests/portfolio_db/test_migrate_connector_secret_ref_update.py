"""``secret_ref`` pattern on binding UPDATE (#1726 item 2, G-7).

Offline checks of ``migrate_connector_secret_ref_update``: the BEFORE UPDATE v2 trigger
rules (changed ref must match the BI pattern or be the disconnect lock of the
old value; the #1630 lock rule kept), the swap order, the requires, the grants
and the demo seeder. The live behaviour is
``test_connector_secret_ref_update_live.py``.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

from portfolio_utils.portfolio_db import (
    _migrate,
    demo_seed as ds,
    migrate_connector_binding_creation as mbc,
    migrate_connector_guards as mcg,
    migrate_connector_secret_ref_update as msu,
)


def _by_name():
    return {t.name: t for t in msu.MIGRATION.tables}


def _ddl() -> str:
    return _by_name()[msu.NEW_TRIGGER].ddl


def test_runs_after_the_binding_creation_migration():
    m = msu.MIGRATION
    assert m.requires == ((mbc.MIGRATION_NAME, mbc.MIGRATION_VERSION),)
    assert (m.name, m.version) == ("portfolio_connector_secret_ref_update", "1")
    assert m.database == "openbb_portfolio"


def test_v2_first_then_the_old_bu_trigger_is_dropped():
    assert [t.name for t in msu.MIGRATION.tables] == [
        "trg_connector_bindings_bu_v2",
        "drop trg_connector_bindings_bu",
    ]
    drop = _by_name()["drop trg_connector_bindings_bu"]
    assert drop.ddl == "DROP TRIGGER IF EXISTS trg_connector_bindings_bu"
    assert drop.guard is None


def test_v2_is_a_guarded_verified_before_update_trigger():
    trg = _by_name()[msu.NEW_TRIGGER]
    assert trg.ddl.startswith(
        "CREATE TRIGGER trg_connector_bindings_bu_v2 BEFORE UPDATE ON "
        "connector_bindings FOR EACH ROW"
    )
    assert trg.guard[1] == (msu.NEW_TRIGGER,)
    assert trg.expect == _migrate.definition_from_ddl(trg.ddl)


def test_v2_checks_a_changed_ref_against_the_bi_pattern():
    ddl = _ddl()
    # byte comparison: a case-only / ICU-folded change is still a change
    assert (
        "IF NOT (CAST(NEW.secret_ref AS BINARY) <=> CAST(OLD.secret_ref AS BINARY))"
        in ddl
    )
    assert (
        "NOT (REGEXP_LIKE(NEW.secret_ref, '^[A-Za-z0-9._-]{1,64}\\\\z', 'c') <=> 1)"
        in ddl
    )
    # same pattern literal as the BI v2 trigger
    bi = {t.name: t for t in mbc.MIGRATION.tables}[mbc.NEW_TRIGGER].ddl
    pattern = re.search(r"REGEXP_LIKE\(NEW\.secret_ref, '([^']*)'", bi).group(1)
    assert f"'{pattern}'" in ddl
    assert "$'" not in ddl


def test_v2_change_check_is_null_safe():
    """A NULL NEW ref is a change (``<>`` would be NULL and skip the check)."""
    ddl = _ddl()
    assert " <> " not in ddl and "!=" not in ddl
    # a NULL or empty NEW ref fails the pattern (NULL <=> 1 is false, {1,64})
    assert "NOT (REGEXP_LIKE(NEW.secret_ref, " in ddl and "{1,64}" in ddl


def test_v2_allows_exactly_the_disconnect_lock_of_the_old_ref():
    assert (
        "NOT (CAST(NEW.secret_ref AS BINARY) <=> "
        "CAST(CONCAT('locked:', LEFT(OLD.secret_ref, 64)) AS BINARY))"
    ) in _ddl()


def test_v2_keeps_the_locked_ref_rule_of_the_trigger_it_replaces():
    assert mcg._LOCK_RULE in _ddl()  # pylint: disable=protected-access


def test_v2_messages_are_fixed_and_value_free():
    messages = re.findall(r"MESSAGE_TEXT = '([^']*)'", _ddl())
    assert messages == [
        msu.MESSAGE,
        "a locked secret_ref cannot be reset to the ref it locked",
    ]
    for msg in messages:
        assert "NEW." not in msg and "OLD." not in msg


def test_grants_add_nothing_beyond_the_definer_secret_ref_read():
    lines: list[str] = []
    assert msu.run(["--emit-grants=roles"], out=lines.append) == 0
    grants = [ln for ln in "\n".join(lines).splitlines() if ln.startswith("GRANT")]
    assert grants == [
        "GRANT SELECT (secret_ref, state) ON openbb_portfolio.connector_bindings "
        "TO 'pdp_migrator';"
    ]
    assert msu.MIGRATION.table_grants is None


def test_retires_the_old_bu_name_in_the_allow_set():
    retired = _migrate.retired_portfolio_triggers()
    assert retired["trg_connector_bindings_bu"] == {
        (msu.MIGRATION_NAME, msu.MIGRATION_VERSION)
    }
    assert msu.NEW_TRIGGER in _migrate.declared_portfolio_triggers()[msu.TABLE]


def test_demo_seed_applies_it_right_after_binding_creation():
    names = [m.name for m in ds._portfolio_migrations()]  # pylint: disable=W0212
    i = names.index(mbc.MIGRATION_NAME)
    assert names[i + 1] == msu.MIGRATION_NAME


def test_dry_run_prints_the_trigger_and_never_connects():
    out: list[str] = []

    def no_connect(_db):
        raise AssertionError("dry run must not connect")

    assert msu.run([], connect=no_connect, out=out.append) == 0
    text = "\n".join(out)
    assert msu.NEW_TRIGGER in text and "DROP TRIGGER IF EXISTS" in text


# ---- preflight: an empty ref on a live binding cannot be disconnected -------------


def test_preflight_counts_live_bindings_with_an_empty_ref():
    (check,) = msu.MIGRATION.checks
    assert check.code == "empty_secret_ref_not_disconnected"
    assert check.sql == (
        "SELECT COUNT(*) FROM connector_bindings WHERE "
        "(secret_ref = '' OR secret_ref IS NULL) "
        "AND NOT (state <=> 'disconnected')"
    )


class _Cur:
    def __init__(self, state: dict) -> None:
        self.state = state
        self._row = None

    def execute(self, sql, params=None):
        self.state["sql"].append(sql)
        if sql == "SELECT DATABASE()":
            self._row = ("openbb_portfolio",)
        elif sql.startswith("SELECT 1 FROM schema_migrations"):
            self._row = (1,) if params != (msu.MIGRATION_NAME, "1") else None
        elif sql == msu.MIGRATION.checks[0].sql:
            self._row = (self.state["empty"],)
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


def _apply(empty: int) -> tuple[dict, str]:
    state = {"sql": [], "empty": empty, "committed": False}
    lines: list[str] = []
    state["code"] = msu.run(
        ["--apply", "--yes"], connect=lambda _d: _Conn(state), out=lines.append
    )
    return state, "\n".join(lines)


def test_apply_refuses_while_a_live_binding_has_an_empty_ref():
    state, text = _apply(2)
    assert state["code"] == 2 and not state["committed"]
    assert "empty_secret_ref_not_disconnected: 2 row(s)" in text
    assert not any(s.startswith(("CREATE TRIGGER", "DROP")) for s in state["sql"])


def test_apply_proceeds_without_empty_refs():
    state, _ = _apply(0)
    assert state["code"] == 0 and state["committed"]
    assert any(s.startswith("CREATE TRIGGER") for s in state["sql"])


def test_dry_run_shows_the_preflight():
    out: list[str] = []
    assert msu.run([], connect=lambda _d: 1 / 0, out=out.append) == 0
    assert "-- preflight empty_secret_ref_not_disconnected" in "\n".join(out)


def test_docstring_records_the_double_lock_limit():
    assert "locked:locked:" in (msu.__doc__ or "")

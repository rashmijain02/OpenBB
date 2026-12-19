"""Trigger allow-set: names a later migration drops are retired (#1754).

``declared_portfolio_triggers`` admits every name any ``migrate_*`` declares.
A name that a later migration drops (``DROP TRIGGER IF EXISTS``) is admitted
only while that migration is not recorded in ``schema_migrations``; after it is
recorded, a trigger planted under the retired name is refused like any other
undeclared trigger. The retirements are derived from the migrations' DDL.
"""

# ruff: noqa: D101, D102, D103, S101
# pylint: disable=protected-access

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import (
    _migrate as m,
    migrate_connector_binding_creation as mbc,
    migrate_erasure_hardening as meh,
    migrate_erasure_lifecycle_guard as melg,
    migrate_erasure_repoint as mer,
)

BODY = "    SIGNAL SQLSTATE '45000';"


def _row(mig) -> tuple[str, str]:
    return (mig.MIGRATION.name, mig.MIGRATION.version)


def _migrations() -> dict[tuple[str, str], m.Migration]:
    return {(g.name, g.version): g for g in m.portfolio_migrations()}


def test_retired_names_are_derived_from_the_drops():
    retired = m.retired_portfolio_triggers()
    assert retired["trg_connector_bindings_bi"] == {_row(mbc)}
    assert retired["trg_activity_revisions_bu"] == {_row(mer)}
    assert retired["trg_erasure_revision_repoints_bi"] == {_row(melg)}
    assert retired["trg_activity_revision_lifecycles_erase_bd"] == {_row(melg)}
    for table in ("activities", "transfer_links", "privacy_classifications"):
        assert retired[f"trg_{table}_erase_bd"] == {_row(meh)}
    # #1726: migrate_connector_secret_ref_update retires the v1 BEFORE UPDATE guard
    assert retired["trg_connector_bindings_bu"] == {
        ("portfolio_connector_secret_ref_update", "1")
    }
    # #1607: migrate_activity_supersession retires the v1 lifecycle INSERT guard
    assert retired["trg_activity_revision_lifecycles_bi"] == {
        ("portfolio_activity_supersession", "1")
    }
    assert len(retired) == 9
    # a v2 replacement is not retired
    assert "trg_connector_bindings_bi_v2" not in retired


def test_a_retired_name_is_never_redeclared_after_its_drop():
    """No migration that runs after a drop (requires it) declares the name again."""
    migs = _migrations()

    def prerequisites(key):
        seen, todo = set(), list(migs[key].requires)
        while todo:
            k = todo.pop()
            if k not in seen:
                seen.add(k)
                todo.extend(migs[k].requires)
        return seen

    for name, droppers in m.retired_portfolio_triggers().items():
        declarers = {
            k
            for k, g in migs.items()
            if any(t.name == name for t in g.tables if t.expect)
        }
        assert declarers and not declarers & droppers, name
        for declarer in declarers:
            assert not droppers & prerequisites(declarer), name


def test_drop_and_recreate_in_one_migration_does_not_retire():
    mig = m.Migration(
        "x",
        "1",
        (
            m.Table("drop trg_t_bu", "DROP TRIGGER IF EXISTS trg_t_bu"),
            m.trigger("trg_t_bu", "t", "UPDATE", BODY),
        ),
    )
    assert m._retired_triggers([mig]) == {}


# ---- the allow-set on --apply ---------------------------------------------


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        u = " ".join(sql.split()).upper()
        self._row = None
        if u.startswith("SELECT DATABASE"):
            self._row = ("openbb_portfolio",)
        elif u.startswith("SELECT 1 FROM SCHEMA_MIGRATIONS"):
            self.conn.version_queries.append(tuple(params))
            self._row = (1,) if tuple(params) in self.conn.recorded else None
        elif u.startswith("SELECT TRIGGER_NAME"):
            self.conn.unexpected_params.append(params)
        elif u.startswith("CREATE TRIGGER"):
            self.conn.created.append(sql.split()[2])

    def fetchone(self):
        return self._row


class Conn:
    def __init__(self, recorded=()):
        self.recorded = set(recorded)
        self.version_queries: list = []
        self.unexpected_params: list = []
        self.created: list = []

    def cursor(self):
        return Cursor(self)

    def commit(self):
        pass

    def close(self):
        pass


def _allowed_names(conn, table) -> set[str]:
    """Names admitted for ``table`` (single-table migrations only)."""
    (params,) = conn.unexpected_params
    assert params[0] == table
    pairs = list(zip(params[1::2], params[2::2]))
    return {n for t, n in pairs if t == table}


def _probe(table: str) -> m.Migration:
    """Build a future migration that guards ``table``."""
    return m.Migration(
        "probe_1754", "1", (m.trigger("trg_probe", table, "UPDATE", BODY),)
    )


def _apply(conn, mig):
    out: list[str] = []
    rc = m.run_migration(
        mig, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    return rc, "\n".join(out)


@pytest.mark.parametrize(
    ("table", "name", "dropper"),
    [
        ("connector_bindings", "trg_connector_bindings_bi", mbc),
        ("activity_revisions", "trg_activity_revisions_bu", mer),
        ("erasure_revision_repoints", "trg_erasure_revision_repoints_bi", melg),
        (
            "activity_revision_lifecycles",
            "trg_activity_revision_lifecycles_erase_bd",
            melg,
        ),
        ("activities", "trg_activities_erase_bd", meh),
    ],
)
def test_retired_name_is_admitted_only_until_its_drop_is_recorded(table, name, dropper):
    before = Conn()
    rc, out = _apply(before, _probe(table))
    assert rc == 0, out
    assert name in _allowed_names(before, table)
    assert _row(dropper) in before.version_queries

    after = Conn(recorded={_row(dropper)})
    rc, out = _apply(after, _probe(table))
    assert rc == 0, out
    allowed = _allowed_names(after, table)
    assert name not in allowed
    # the replacement and the table's other declared triggers stay admitted
    assert "trg_probe" in allowed
    assert allowed == (m.declared_portfolio_triggers()[table] - {name}) | {"trg_probe"}


def test_the_dropping_migration_itself_admits_the_name_it_drops():
    """While mbc is being applied its version row is absent: the old BI is allowed."""
    conn = Conn(recorded={tuple(r) for r in mbc.MIGRATION.requires})
    rc, out = _apply(conn, mbc.MIGRATION)
    assert rc == 0, out
    assert "trg_connector_bindings_bi" in _allowed_names(conn, "connector_bindings")


def test_tables_without_retired_names_issue_no_version_queries():
    conn = Conn()
    rc, out = _apply(conn, _probe("t_no_retired"))
    assert rc == 0, out
    # only the migration's own version row is looked up
    assert conn.version_queries == [("probe_1754", "1")]


def test_every_drop_trigger_ddl_is_recognised():
    """A drop the regex misses would silently keep a retired name admitted."""
    seen = 0
    for mig in m.portfolio_migrations():
        for t in mig.tables:
            if "drop trigger" in t.ddl.lower():
                seen += 1
                assert m._DROP_TRIGGER_DDL.fullmatch(t.ddl.strip()), (mig.name, t.name)
    assert seen >= 8


@pytest.mark.parametrize(
    "ddl",
    [
        "drop trigger if exists trg_x",
        "DROP TRIGGER IF EXISTS `trg_x`",
        "Drop  Trigger\nIf Exists trg_x",
    ],
)
def test_drop_trigger_regex_is_case_and_backtick_tolerant(ddl):
    found = m._DROP_TRIGGER_DDL.fullmatch(ddl)
    assert found and found.group("name") == "trg_x"

"""An existing trigger is verified by definition, not just by name (#1681)."""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import _migrate as m

BODY = "    IF NEW.x IS NULL THEN\n        SIGNAL SQLSTATE '45000';\n    END IF;"
TRG = m.trigger("trg_t1_bu", "t1", "UPDATE", BODY)
MIG = m.Migration(name="g", version="1", tables=(TRG,))
DEFINER = "pdp_migrator@%"
MODE = "STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION"  # session and stored (#1727)


def _row(**over):
    row = {
        "statement": f"BEGIN\n{BODY}\nEND",
        "timing": "BEFORE",
        "event": "UPDATE",
        "table": "t1",
        "definer": DEFINER,
        "sql_mode": MODE,
    }
    row.update(over)
    keys = ("statement", "timing", "event", "table", "definer", "sql_mode")
    return tuple(row[k] for k in keys)


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        self.conn.log.append(sql)
        s = sql.strip()
        if s.upper().startswith("SELECT DATABASE"):
            self._row = ("openbb_portfolio",)
        elif s.upper().startswith("SELECT CURRENT_USER"):
            self._row = (DEFINER, MODE)
        elif s.startswith("SELECT 1 FROM schema_migrations"):
            self._row = None
        elif s.startswith("SELECT 1 FROM information_schema.TRIGGERS"):
            self._row = (1,) if self.conn.existing is not None else None
        elif s.startswith("SELECT ACTION_STATEMENT"):
            self.conn.definition_params.append(params)
            self._row = self.conn.existing
        else:
            self._row = None

    def fetchone(self):
        return self._row


class Conn:
    def __init__(self, existing=None):
        self.existing = existing
        self.log: list[str] = []
        self.definition_params: list = []

    def cursor(self):
        return Cursor(self)

    def commit(self):
        pass

    def close(self):
        pass


def _run(conn):
    out: list[str] = []
    rc = m.run_migration(
        MIG, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    return rc, "\n".join(out)


def _recorded(conn):
    return any(s.startswith("INSERT INTO schema_migrations") for s in conn.log)


def test_trigger_carries_its_expected_definition():
    assert TRG.expect == m.TriggerDefinition(
        table="t1", timing="BEFORE", event="UPDATE", statement=f"BEGIN\n{BODY}\nEND"
    )
    # a Table built by hand (three positional fields) still works
    assert m.Table("t", "CREATE TABLE IF NOT EXISTS t (id INT)").expect is None


def test_matching_existing_trigger_is_a_noop():
    conn = Conn(existing=_row())
    rc, out = _run(conn)
    assert rc == 0, out
    assert "trg_t1_bu already present" in out
    assert not [s for s in conn.log if s.startswith("CREATE TRIGGER")]
    assert conn.definition_params == [("trg_t1_bu",)]
    assert _recorded(conn)


def test_whitespace_only_differences_are_ignored():
    stored = "BEGIN\r\n" + BODY.replace("    ", "\t").replace("\n", "\r\n  ") + " END"
    rc, out = _run(Conn(existing=_row(statement=stored)))
    assert rc == 0, out


def test_timing_event_and_table_case_is_ignored():
    rc, out = _run(Conn(existing=_row(timing="before", event="update", table="T1")))
    assert rc == 0, out


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("statement", "BEGIN\nEND"),  # emptied body (the #1677 review case)
        ("statement", f"BEGIN\n{BODY.replace('IS NULL', 'IS NOT NULL')}\nEND"),
        ("timing", "AFTER"),
        ("event", "INSERT"),
        ("table", "t2"),
        ("definer", "root@localhost"),
    ],
)
def test_mismatched_existing_trigger_refuses_before_recording(field, value):
    conn = Conn(existing=_row(**{field: value}))
    rc, out = _run(conn)
    assert rc == 2, out
    assert "trg_t1_bu" in out and field in out
    assert "DROP TRIGGER" in out  # tells the owner what to do
    assert not [s for s in conn.log if s.startswith("CREATE TRIGGER")]
    assert not _recorded(conn)


def test_refusal_never_echoes_the_stored_body():
    conn = Conn(existing=_row(statement="BEGIN SET @secret_marker = 1; END"))
    rc, out = _run(conn)
    assert rc == 2
    assert "secret_marker" not in out


def test_trigger_vanishing_between_guard_and_check_refuses():
    class Racy(Conn):
        def cursor(self):
            cur = Cursor(self)
            orig = cur.execute

            def execute(sql, params=None):
                orig(sql, params)
                if sql.startswith("SELECT ACTION_STATEMENT"):
                    cur._row = None  # pylint: disable=protected-access

            cur.execute = execute
            return cur

    rc, out = _run(Racy(existing=_row()))
    assert rc == 2, out


def test_absent_trigger_is_created_without_definition_check():
    conn = Conn(existing=None)
    rc, out = _run(conn)
    assert rc == 0, out
    assert [s for s in conn.log if s.startswith("CREATE TRIGGER trg_t1_bu")]
    assert conn.definition_params == []


def test_drop_then_recreate_in_one_migration_is_not_refused():
    """A later statement may DROP a trigger and re-create it (replace pattern)."""

    class DropAware(Conn):
        def cursor(self):
            cur = Cursor(self)
            orig = cur.execute

            def execute(sql, params=None):
                if sql.startswith("DROP TRIGGER"):
                    self.existing = None
                orig(sql, params)

            cur.execute = execute
            return cur

    mig = m.Migration(
        name="g",
        version="1",
        tables=(m.Table("drop trg_t1_bu", "DROP TRIGGER IF EXISTS trg_t1_bu"), TRG),
    )
    conn = DropAware(existing=_row(statement="BEGIN\nEND"))
    rc = m.run_migration(
        mig, ["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None
    )
    assert rc == 0
    assert [s for s in conn.log if s.startswith("CREATE TRIGGER trg_t1_bu")]


def _portfolio_migrations():
    import importlib  # pylint: disable=import-outside-toplevel
    import pkgutil  # pylint: disable=import-outside-toplevel

    from portfolio_utils import (  # pylint: disable=import-outside-toplevel
        portfolio_db,
    )

    found = []
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if not info.name.startswith("migrate_"):
            continue
        module = importlib.import_module(f"{portfolio_db.__name__}.{info.name}")
        found += [v for v in vars(module).values() if isinstance(v, m.Migration)]
    return found


def test_every_migration_trigger_is_verified_by_definition():
    triggers = [
        t
        for mig in _portfolio_migrations()
        for t in mig.tables
        if t.ddl.lstrip().upper().startswith("CREATE TRIGGER")
    ]
    assert len(triggers) > 40  # all trigger migrations were found
    for t in triggers:
        assert t.expect is not None, t.name
        assert t.ddl.endswith(t.expect.statement), t.name
        assert f" {t.expect.timing} {t.expect.event} ON {t.expect.table} " in t.ddl

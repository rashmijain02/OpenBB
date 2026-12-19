"""Trigger verification hardening follow-ups from the #1681 review (#1727).

1. ``trigger()`` (and the mirror's trigger builders) refuse ``--`` / ``#`` line
   comments in a body: whitespace normalisation could otherwise hide a planted
   copy that turns a comment into code.
2. The stored ``SQL_MODE`` is compared with the applying session's, and an
   undeclared trigger on a table this migration guards refuses ``--apply``
   (per-table allow-set derived from every declared migration).
3. The SnapTrade mirror migrations verify an existing trigger's definition
   (body, timing, event, table, definer, sql_mode), not just its name.
"""

# ruff: noqa: D101, D102, D103
# pylint: disable=protected-access

from __future__ import annotations

import dataclasses
import re

import pytest
from portfolio_utils.portfolio_db import (
    _migrate as m,
    migrate_consent_revocation_final as mf,
)
from portfolio_utils.snaptrade_cache import (
    migrate_mirror_erasure as mme,
    migrate_source_mirror as mm,
)

BODY = "    IF NEW.x IS NULL THEN\n        SIGNAL SQLSTATE '45000';\n    END IF;"
TRG = m.trigger("trg_t1_bu", "t1", "UPDATE", BODY)
MIG = m.Migration(name="g", version="1", tables=(TRG,))
DEFINER = "pdp_migrator@%"
MODE = "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION"


# ---- 1. line comments -------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "    -- note\n    SIGNAL SQLSTATE '45000';",
        "    SIGNAL SQLSTATE '45000'; # note",
        "    SET @a = 1--1;",
        "    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'a#b';",
    ],
)
def test_trigger_rejects_line_comment_markers(body):
    with pytest.raises(ValueError, match="comment"):
        m.trigger("trg_x", "t", "INSERT", body)
    with pytest.raises(ValueError, match="comment"):
        mm._trigger("t", "INSERT", body)


def test_plain_body_is_accepted():
    assert m.trigger("trg_x", "t", "INSERT", BODY).expect is not None


def test_no_declared_trigger_body_has_a_line_comment():
    stmts = [t.ddl for mig in _portfolio_migrations() for t in mig.tables]
    stmts += [s.sql for s in mm.statements() if s.kind == "trigger"]
    stmts += [s.sql for s in mme.erasure_table_triggers() + mme.insert_guards()]
    stmts += [s.sql for s in mme.delete_triggers()]
    triggers = [s for s in stmts if s.startswith("CREATE TRIGGER")]
    assert len(triggers) > 80
    for sql in triggers:
        assert "--" not in sql and "#" not in sql, sql.split()[2]


# ---- fakes ------------------------------------------------------------------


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
    return tuple(
        row[k] for k in ("statement", "timing", "event", "table", "definer", "sql_mode")
    )


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def execute(self, sql, params=None):
        self.conn.log.append((sql, params))
        s = " ".join(sql.split())
        u = s.upper()
        self._row = None
        if u.startswith("SELECT DATABASE"):
            self._row = (self.conn.db,)
        elif u.startswith("SELECT CURRENT_USER"):
            self._row = (DEFINER, self.conn.session_mode)
        elif "SCHEMA_MIGRATIONS" in u and u.startswith("SELECT"):
            key = params[-1]
            self._row = (1,) if key in self.conn.versions else None
        elif u.startswith("SELECT 1 FROM INFORMATION_SCHEMA.TRIGGERS"):
            self._row = (1,) if params[0] in self.conn.existing else None
        elif u.startswith("SELECT ACTION_STATEMENT"):
            self._row = self.conn.existing.get(params[0])
        elif u.startswith("SELECT TRIGGER_NAME"):
            self.conn.unexpected_params.append(params)
            self._row = self.conn.unexpected
        elif u.startswith("CREATE TRIGGER"):
            self.conn.created.append(s.split()[2])

    def fetchone(self):
        return self._row

    def close(self):
        pass


class Conn:
    def __init__(self, existing=None, unexpected=None, db="openbb_portfolio"):
        self.existing = dict(existing or {})
        self.unexpected = unexpected
        self.unexpected_params: list = []
        self.session_mode = MODE
        self.db = db
        self.versions: set = set()
        self.log: list = []
        self.created: list[str] = []
        self.commits = 0

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass

    def recorded(self):
        return any(s.startswith("INSERT INTO schema_migrations") for s, _ in self.log)


def _run(conn, mig=MIG):
    out: list[str] = []
    rc = m.run_migration(
        mig, ["--apply", "--yes"], connect=lambda _d: conn, out=out.append
    )
    return rc, "\n".join(out)


# ---- 2a. SQL_MODE -----------------------------------------------------------


def test_matching_sql_mode_in_any_order_is_accepted():
    reordered = ",".join(reversed(MODE.split(",")))
    rc, out = _run(Conn(existing={"trg_t1_bu": _row(sql_mode=reordered)}))
    assert rc == 0, out


@pytest.mark.parametrize(
    "mode", ["", "NO_ENGINE_SUBSTITUTION", MODE + ",ANSI_QUOTES", "ANSI"]
)
def test_different_sql_mode_refuses(mode):
    conn = Conn(existing={"trg_t1_bu": _row(sql_mode=mode)})
    rc, out = _run(conn)
    assert rc == 2, out
    assert "trg_t1_bu" in out and "sql_mode" in out and "DROP TRIGGER" in out
    assert not conn.recorded()


# ---- 2b. unexpected triggers ------------------------------------------------


def test_unexpected_trigger_on_a_guarded_table_refuses_before_any_ddl():
    conn = Conn(unexpected=("trg_planted_follows", "t1"))
    rc, out = _run(conn)
    assert rc == 2, out
    assert "trg_planted_follows" in out and "t1" in out
    assert "SHOW CREATE TRIGGER trg_planted_follows" in out
    assert "DROP TRIGGER trg_planted_follows" in out
    assert conn.created == []  # refused before any trigger DDL
    assert not conn.recorded()


def test_no_unexpected_trigger_applies():
    conn = Conn()
    rc, out = _run(conn)
    assert rc == 0, out
    assert conn.created == ["trg_t1_bu"] and conn.recorded()
    (params,) = conn.unexpected_params
    assert params == ("t1", "t1", "trg_t1_bu")


def test_migration_without_triggers_skips_the_check():
    mig = m.Migration("g", "1", (m.Table("t", "CREATE TABLE IF NOT EXISTS t (i INT)"),))
    conn = Conn(unexpected=("trg_any", "t"))
    rc, out = _run(conn, mig)
    assert rc == 0, out
    assert conn.unexpected_params == []


def test_allow_set_includes_triggers_other_migrations_declare_on_the_table():
    """A table guarded by several migrations is not refused for their triggers."""
    registry = m.declared_portfolio_triggers()
    by_table: dict[str, set[str]] = {}
    for mig in _portfolio_migrations():
        for t in mig.tables:
            if t.expect is not None:
                by_table.setdefault(t.expect.table, set()).add(t.name)
    assert registry == {k: frozenset(v) for k, v in by_table.items()}
    assert any(len(v) > 1 for v in registry.values())

    conn = Conn()
    rc, out = _run(conn, dataclasses.replace(mf.MIGRATION, requires=()))
    assert rc == 0, out
    (params,) = conn.unexpected_params
    tables = {t.expect.table for t in mf.MIGRATION.tables if t.expect}
    assert params[: len(tables)] == tuple(sorted(tables))
    pairs = set(zip(params[len(tables) :: 2], params[len(tables) + 1 :: 2]))
    assert pairs == {(tb, n) for tb in tables for n in registry[tb]}


def test_unexpected_query_is_parameterised_and_limited():
    conn = Conn()
    _run(conn)
    sql = next(s for s, _ in conn.log if s.startswith("SELECT TRIGGER_NAME"))
    assert "TRIGGER_SCHEMA = DATABASE()" in sql and sql.rstrip().endswith("LIMIT 1")
    assert "trg_t1_bu" not in sql and "'t1'" not in sql


# ---- 3. mirror migrations ---------------------------------------------------


def _mirror_def(sql: str, **over) -> tuple:
    mt = re.match(r"CREATE TRIGGER (\w+) (\w+) (\w+) ON (\w+)", sql)
    _name, timing, event, table = mt.groups()
    row = {
        "statement": sql[sql.index("BEGIN") :],
        "timing": timing,
        "event": event,
        "table": table,
        "definer": DEFINER,
        "sql_mode": MODE,
    }
    row.update(over)
    return tuple(
        row[k] for k in ("statement", "timing", "event", "table", "definer", "sql_mode")
    )


@pytest.fixture
def mirror_env(monkeypatch):
    for k, v in {
        "PDP_MIRROR_DB_HOST": "127.0.0.1",
        "PDP_MIRROR_DB_PORT": "1",
        "PDP_MIRROR_DB_USER": "migrator",
        "PDP_MIRROR_DB_PASSWORD": "x",
        "PDP_MIRROR_DB_NAME": mm.TARGET_DATABASE,
    }.items():
        monkeypatch.setenv(k, v)


def _mirror_trigger(module):
    if module is mm:
        return next(s for s in mm.statements() if s.kind == "trigger")
    return mme.erasure_table_triggers()[0]


def _mirror_conn(module, **over):
    st = _mirror_trigger(module)
    conn = Conn(existing={st.name: _mirror_def(st.sql, **over)}, db="mirror_db")
    if module is mme:
        conn.versions.add(mme.REQUIRES)
    return conn, st


@pytest.mark.parametrize("module", [mm, mme])
def test_mirror_matching_existing_trigger_is_kept(module, capsys):
    conn, st = _mirror_conn(module)
    assert module._apply(conn, "mirror_db") == 0, capsys.readouterr()
    assert st.name not in conn.created
    assert conn.recorded()


@pytest.mark.parametrize("module", [mm, mme])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("statement", "BEGIN\nEND"),  # planted empty guard (the #1677 case)
        ("definer", "root@localhost"),
        ("sql_mode", "ANSI"),
        ("timing", "AFTER"),
    ],
)
def test_mirror_mismatched_existing_trigger_refuses(module, field, value, capsys):
    conn, st = _mirror_conn(module, **{field: value})
    assert module._apply(conn, "mirror_db") == 2
    err = capsys.readouterr().err
    assert st.name in err and field in err and f"DROP TRIGGER {st.name}" in err
    assert "BEGIN\nEND" not in err
    assert not conn.recorded()


@pytest.mark.parametrize("module", [mm, mme])
def test_mirror_unexpected_trigger_refuses_before_ddl(module, capsys):
    conn = Conn(unexpected=("trg_planted", "source_accounts"), db="mirror_db")
    if module is mme:
        conn.versions.add(mme.REQUIRES)
    assert module._apply(conn, "mirror_db") == 2
    err = capsys.readouterr().err
    assert "trg_planted" in err and "source_accounts" in err
    assert "SHOW CREATE TRIGGER trg_planted" in err
    assert conn.created == []
    ddl = [s for s, _ in conn.log if s.lstrip().startswith(("CREATE", "DROP"))]
    assert all("schema_migrations" in s for s in ddl), ddl
    assert not conn.recorded()


def test_mirror_allow_set_covers_both_mirror_migrations():
    allowed = mm.declared_triggers()
    stmts = [s for s in mm.statements() if s.kind == "trigger"]
    stmts += mme.erasure_table_triggers() + mme.insert_guards() + mme.delete_triggers()
    assert allowed == {
        t: frozenset(s.name for s in stmts if s.table == t)
        for t in {s.table for s in stmts}
    }


# ---- helpers ----------------------------------------------------------------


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


def test_source_mirror_accepts_the_mirror_erasure_replacement(capsys):
    """Re-applying source_mirror_001 after mirror_erasure_001 (both version rows
    forgotten) finds the erasure-aware ``_bd`` trigger under the same name: that
    is a declared definition, not a mismatch. Anything else still refuses.
    """
    st = mme.delete_triggers()[0]
    conn = Conn(existing={st.name: _mirror_def(st.sql)}, db="mirror_db")
    assert mm._apply(conn, "mirror_db") == 0, capsys.readouterr()
    assert st.name not in conn.created and conn.recorded()

    conn = Conn(
        existing={st.name: _mirror_def(st.sql, statement="BEGIN\nEND")},
        db="mirror_db",
    )
    assert mm._apply(conn, "mirror_db") == 2
    assert "statement" in capsys.readouterr().err

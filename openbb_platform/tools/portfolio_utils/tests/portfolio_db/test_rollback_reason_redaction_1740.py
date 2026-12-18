"""#1740: rollback reason follow-ups from the #1714 review (offline, synthetic).

* argparse errors print a fixed code and never echo an argument (rollback CLI
  and the connector CLI, both of which take reasons).
* one multi-line rule: a reason with an interior newline is refused by the
  reason file (all operator CLIs) as it already is by the owner route.
* ``redact_rollback_reasons`` rewrites pre-#1714 raw reasons to their
  ``sha256:<hex>``, counts only, the append-only trigger restored afterwards.
"""

# ruff: noqa: D101, D102, D103, D107, S101, S608

from __future__ import annotations

import hashlib
import json
import logging
import uuid

import pytest
from portfolio_utils.portfolio_db import (
    connector_cli,
    migrate_pointer_rollback as mr,
    operator_auth as oa,
    redact_rollback_reasons as rr,
)
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr

CANARY = "canary-1740 private reason text"
OWNER = "00000000-0000-4000-8000-00000000000a"
G1, G2 = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))


# ---- item 2: argparse never echoes an argument -----------------------------------


def _rollback_argv(reason_file: str) -> list[str]:
    return [
        "rollback",
        "--owner",
        OWNER,
        "--account",
        G1,
        "--resource",
        "positions",
        "--to",
        G1,
        "--expect-current",
        G2,
        "--reason-file",
        reason_file,
    ]


@pytest.mark.parametrize(
    "extra",
    [
        ["--reas", CANARY],
        ["-r", CANARY],
        ["--Reason", CANARY],
        [f"--Reason={CANARY}"],
        [CANARY],
    ],
)
def test_rollback_cli_argparse_error_is_fixed(tmp_path, capsys, extra):
    argv = [*_rollback_argv(str(tmp_path / "r.txt")), *extra]
    with pytest.raises(SystemExit) as info:
        pr.main(argv, connect=pytest.fail, out=print, environ={})
    captured = capsys.readouterr()
    assert info.value.code == 2
    assert json.loads(captured.err) == {"refused": oa.ARGUMENTS_INVALID}
    assert "canary" not in captured.out + captured.err


def test_rollback_cli_bad_choice_is_not_echoed(capsys):
    argv = ["list", "--owner", OWNER, "--account", G1, "--resource", CANARY]
    with pytest.raises(SystemExit):
        pr.main(argv, connect=pytest.fail, out=print, environ={})
    captured = capsys.readouterr()
    assert "canary" not in captured.out + captured.err


def test_rollback_cli_bad_subcommand_is_not_echoed(capsys):
    with pytest.raises(SystemExit):
        pr.main([CANARY], connect=pytest.fail, out=print, environ={})
    captured = capsys.readouterr()
    assert "canary" not in captured.out + captured.err


@pytest.mark.parametrize(
    "extra", [["--Reason", CANARY], ["-r", CANARY], ["--confirm"], [CANARY]]
)
def test_connector_cli_argparse_error_is_fixed(capsys, extra):
    with pytest.raises(SystemExit) as info:
        connector_cli.main(
            ["status", "--owner", OWNER, *extra], repo=None, environ={}, out=print
        )
    captured = capsys.readouterr()
    assert info.value.code == 2
    assert json.loads(captured.err) == {"refused": oa.ARGUMENTS_INVALID}
    assert "canary" not in captured.out + captured.err


def test_quiet_parser_help_still_works(capsys):
    with pytest.raises(SystemExit) as info:
        pr.main(["--help"], connect=pytest.fail, out=print, environ={})
    assert info.value.code == 0
    assert "rollback" in capsys.readouterr().out


# ---- item 4: one multi-line rule ---------------------------------------------


@pytest.mark.parametrize("text", ["line one\nline two", "a\r\nb", "a\x0bb", "a\x1fb"])
def test_reason_text_with_an_interior_line_break_is_refused(text):
    with pytest.raises(oa.Refused) as info:
        oa.reason_text_digest(text)
    assert info.value.code == "reason_invalid"


def test_reason_file_with_an_interior_line_break_is_refused(tmp_path):
    path = tmp_path / "r.txt"
    path.write_text(f"{CANARY}\nsecond line\n", encoding="utf-8")
    with pytest.raises(oa.Refused) as info:
        oa.reason_digest(str(path))
    assert info.value.code == "reason_invalid"


def test_reason_file_trailing_newline_and_tab_still_accepted(tmp_path):
    path = tmp_path / "r.txt"
    path.write_text(f"\n{CANARY}\twith tab\r\n", encoding="utf-8")
    expect = hashlib.sha256(f"{CANARY}\twith tab".encode()).hexdigest()
    assert oa.reason_digest(str(path)) == expect


def test_rollback_cli_refuses_a_multi_line_reason_file(tmp_path):
    path = tmp_path / "r.txt"
    path.write_text("first\nsecond\n", encoding="utf-8")
    env = {oa.OWNER_ID_ENV: OWNER}
    lines: list[str] = []
    code = pr.main(
        _rollback_argv(str(path)), connect=pytest.fail, out=lines.append, environ=env
    )
    assert code == 2 and json.loads(lines[-1]) == {"refused": "reason_invalid"}


# ---- item 1: redaction of pre-#1714 raw reasons ---------------------------------


TRIGGER = f"trg_{mr.TABLE}_bu"
DEFINER = "migrator@%"
SQL_MODE = "STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION"


def _migration_trigger(sql_mode: str = SQL_MODE) -> tuple:
    """``information_schema.TRIGGERS`` row incl. ``SQL_MODE`` (#1727)."""
    return (
        rr.TRIGGER.expect.statement,
        "BEFORE",
        "UPDATE",
        mr.TABLE,
        DEFINER,
        sql_mode,
    )


class Cursor:
    def __init__(self, db: FakeDb) -> None:
        self.db = db
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.db.log.append(sql.split("\n", maxsplit=1)[0])
        s = " ".join(sql.split())
        db = self.db
        if s == "SELECT DATABASE()":
            self._result = [(db.database,)]
        elif s == "SELECT CURRENT_USER(), @@SESSION.sql_mode":
            self._result = [(DEFINER, db.sql_mode)]
        elif s.startswith("SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE"):
            self._result = [(n, mr.TABLE) for n in db.undeclared]
        elif s.startswith("SELECT ACTION_STATEMENT"):
            self._result = [db.trigger] if db.trigger else []
        elif s.startswith("SELECT COUNT(id)"):
            self._result = [(len(db.rows),)]
        elif s.startswith("SELECT id, reason"):
            self._result = [
                (i, r) for i, r in sorted(db.rows.items()) if not rr.is_hashed(r)
            ]
        elif s.startswith("DROP TRIGGER"):
            db.trigger = None
        elif s.startswith("CREATE TRIGGER"):
            if db.fail_create:
                raise RuntimeError("create failed")
            # MySQL stores the creating session's definer and sql_mode
            db.trigger = _migration_trigger(db.sql_mode)
        elif s.startswith("UPDATE"):
            if db.trigger:
                raise RuntimeError("append-only")
            if db.fail_update:
                raise db.fail_update
            new, rid, _pattern = params
            self.rowcount = 0
            if rid in db.rows and not rr.is_hashed(db.rows[rid]):
                db.pending[rid] = new
                self.rowcount = 1
        else:  # pragma: no cover
            raise AssertionError(s)

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)


class FakeDb:
    def __init__(self, rows: dict[str, str]) -> None:
        self.database = "openbb_portfolio"
        self.rows = dict(rows)
        self.pending: dict[str, str] = {}
        self.trigger: tuple | None = _migration_trigger()
        self.sql_mode = SQL_MODE
        self.undeclared: list[str] = []
        self.log: list[str] = []
        self.fail_update: Exception | None = None
        self.fail_create = False
        self.closed = False

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.rows.update(self.pending)
        self.pending.clear()

    def rollback(self) -> None:
        self.pending.clear()

    def close(self) -> None:
        self.closed = True


HASHED = "sha256:" + "a" * 64


def _rows() -> dict[str, str]:
    return {
        "r1": f"  {CANARY} one  ",
        "r2": HASHED,
        "r3": f"{CANARY} two\twith tab",
    }


def _run(db: FakeDb, *argv: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = rr.run(list(argv), connect=lambda _d: db, out=lines.append)
    return code, lines


def _expected(text: str) -> str:
    return "sha256:" + hashlib.sha256(oa.normalise_reason(text).encode()).hexdigest()


def test_redaction_dry_run_counts_only_and_writes_nothing(caplog):
    db = FakeDb(_rows())
    with caplog.at_level(logging.DEBUG):
        code, lines = _run(db)
    assert code == 0
    assert json.loads(lines[-1]) == {
        "applied": False,
        "rows": 3,
        "raw_reasons": 2,
        "redacted": 0,
    }
    assert db.rows == _rows() and db.trigger is not None
    assert not any(s.startswith(("DROP", "UPDATE", "CREATE")) for s in db.log)
    assert "canary" not in "".join(lines) + caplog.text


def test_redaction_apply_rewrites_raw_reasons_and_restores_the_trigger(caplog):
    db = FakeDb(_rows())
    before = dict(db.rows)
    with caplog.at_level(logging.DEBUG):
        code, lines = _run(db, "--apply", "--yes")
    assert code == 0, lines
    assert json.loads(lines[-1]) == {
        "applied": True,
        "rows": 3,
        "raw_reasons": 2,
        "redacted": 2,
        "remaining_raw": 0,
    }
    assert db.rows["r1"] == _expected(before["r1"])
    assert db.rows["r3"] == _expected(before["r3"])
    assert db.rows["r2"] == HASHED
    # same hash the CLI / route keep for the same reason (#1714)
    assert db.rows["r1"] == f"sha256:{oa.reason_text_digest(before['r1'])}"
    assert db.trigger is not None and db.trigger[4] == DEFINER
    assert db.log.index(f"DROP TRIGGER {TRIGGER}") < db.log.index(
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE ON {mr.TABLE} FOR EACH ROW"
    )
    assert "canary" not in "".join(lines) + caplog.text
    assert db.closed


def test_redaction_apply_is_a_no_op_without_raw_reasons():
    db = FakeDb({"r2": HASHED})
    code, lines = _run(db, "--apply", "--yes")
    assert code == 0
    assert json.loads(lines[-1])["redacted"] == 0
    assert not any(s.startswith(("DROP", "UPDATE", "CREATE")) for s in db.log)


def test_redaction_failed_update_rolls_back_and_restores_the_trigger():
    import pymysql  # pylint: disable=import-outside-toplevel

    db = FakeDb(_rows())
    db.fail_update = pymysql.err.OperationalError(1205, f"lock {CANARY}")
    code, lines = _run(db, "--apply", "--yes")
    assert code == 1
    assert db.rows == _rows() and db.trigger is not None
    assert "canary" not in "".join(lines)


def test_redaction_reports_a_trigger_that_could_not_be_restored():
    db = FakeDb(_rows())
    db.fail_create = True
    code, lines = _run(db, "--apply", "--yes")
    assert code == 1
    assert json.loads(lines[-1])["error"] == "trigger_restore_failed"


@pytest.mark.parametrize("field", [0, 4, 5])  # statement, definer, sql_mode
def test_redaction_refuses_when_the_trigger_is_not_the_migration_s(field):
    db = FakeDb(_rows())
    trig = list(db.trigger)
    trig[field] = {0: "BEGIN SET @x = 1; END", 4: "root@localhost", 5: ""}[field]
    db.trigger = tuple(trig)
    code, lines = _run(db, "--apply", "--yes")
    assert code == 2
    assert json.loads(lines[-1]) == {"refused": "trigger_mismatch"}
    assert db.rows == _rows()
    assert not any(s.startswith(("DROP", "UPDATE", "CREATE")) for s in db.log)


def test_redaction_refuses_a_session_with_another_sql_mode():
    db = FakeDb(_rows())
    db.sql_mode = "NO_ENGINE_SUBSTITUTION"  # trigger stored under SQL_MODE
    code, lines = _run(db, "--apply", "--yes")
    assert (code, json.loads(lines[-1])) == (2, {"refused": "trigger_mismatch"})
    assert db.rows == _rows() and _ddl(db) == []


def test_redaction_sql_mode_compares_as_a_set_of_flags():
    db = FakeDb(_rows())
    db.sql_mode = "no_engine_substitution, STRICT_TRANS_TABLES"
    code, _ = _run(db, "--apply", "--yes")
    assert code == 0 and db.trigger[5] == db.sql_mode


@pytest.mark.parametrize("argv", [(), ("--apply", "--yes")])
def test_redaction_refuses_an_undeclared_trigger_on_the_table(argv):
    db = FakeDb(_rows())
    db.undeclared = ["trg_planted_1740"]  # e.g. FOLLOWS the guard (#1727)
    code, lines = _run(db, *argv)
    assert (code, json.loads(lines[-1])) == (2, {"refused": "trigger_unexpected"})
    assert "trg_planted" not in "".join(lines)
    assert db.rows == _rows() and _ddl(db) == []


def test_restore_trigger_refuses_an_undeclared_trigger_on_the_table():
    db = FakeDb(_rows())
    db.trigger = None
    db.undeclared = ["trg_planted_1740"]
    code, lines = _run(db, "--restore-trigger", "--yes")
    assert (code, json.loads(lines[-1])) == (2, {"refused": "trigger_unexpected"})
    assert db.trigger is None and _ddl(db) == []


def test_redaction_refuses_another_database():
    db = FakeDb(_rows())
    code, lines = _run(db, "--database", "openbb_fmp_cache_test", "--apply", "--yes")
    assert code == 2 and db.log == []
    db.database = "other"
    code, lines = _run(db, "--apply", "--yes")
    assert code == 2 and json.loads(lines[-1]) == {"refused": "target_mismatch"}


def test_redaction_apply_asks_for_the_database_name(monkeypatch):
    db = FakeDb(_rows())
    monkeypatch.setattr("builtins.input", lambda _prompt: "nope")
    code, _ = _run(db, "--apply")
    assert code == 2 and db.rows == _rows() and db.log == []


def test_redaction_grants_are_column_scoped_and_revoked():
    lines: list[str] = []
    assert rr.run(["--emit-grants"], out=lines.append) == 0
    text = "\n".join(lines)
    table = f"openbb_portfolio.{mr.TABLE}"
    assert (
        f"GRANT SELECT (id, reason), UPDATE (reason) ON {table} TO 'pdp_migrator';"
        in text
    )
    assert (
        f"REVOKE SELECT (id, reason), UPDATE (reason) ON {table} FROM 'pdp_migrator';"
        in text
    )
    assert "DELETE" not in text and "*.*" not in text


# ---- review LOW 1: crash between DROP and CREATE ----------------------------


def _ddl(db: FakeDb) -> list[str]:
    return [s for s in db.log if s.startswith(("DROP", "UPDATE", "CREATE"))]


@pytest.mark.parametrize("argv", [(), ("--apply", "--yes")])
def test_redaction_refuses_a_missing_trigger_distinctly(argv):
    db = FakeDb(_rows())
    db.trigger = None
    code, lines = _run(db, *argv)
    assert (code, json.loads(lines[-1])) == (2, {"refused": "trigger_missing"})
    assert db.rows == _rows() and _ddl(db) == []


def test_restore_trigger_recreates_the_exact_trigger_only_when_missing():
    db = FakeDb(_rows())
    db.fail_create = True
    assert _run(db, "--apply", "--yes")[0] == 1  # "killed" before CREATE
    assert db.trigger is None
    db.fail_create = False
    assert json.loads(_run(db)[1][-1]) == {"refused": "trigger_missing"}
    db.log.clear()
    code, lines = _run(db, "--restore-trigger", "--yes")
    assert (code, json.loads(lines[-1])) == (0, {"restored": True, "trigger": TRIGGER})
    assert _ddl(db) == [
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE ON {mr.TABLE} FOR EACH ROW"
    ]
    assert db.trigger == _migration_trigger(SQL_MODE)
    code, lines = _run(db)  # verifies again; the redaction had committed
    assert code == 0 and json.loads(lines[-1])["raw_reasons"] == 0


@pytest.mark.parametrize("matching", [True, False])
def test_restore_trigger_refuses_when_a_trigger_is_present(matching):
    db = FakeDb(_rows())
    if not matching:
        db.trigger = ("BEGIN SET @x = 1; END", *db.trigger[1:])
    before = db.trigger
    code, lines = _run(db, "--restore-trigger", "--yes")
    assert (code, json.loads(lines[-1])) == (2, {"refused": "trigger_present"})
    assert db.trigger == before and _ddl(db) == []


def test_restore_trigger_asks_for_the_database_name(monkeypatch):
    db = FakeDb(_rows())
    db.trigger = None
    monkeypatch.setattr("builtins.input", lambda _prompt: "nope")
    code, _ = _run(db, "--restore-trigger")
    assert code == 2 and db.trigger is None and db.log == []

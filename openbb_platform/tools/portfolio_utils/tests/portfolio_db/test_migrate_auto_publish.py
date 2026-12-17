"""Auto-publish policy migration (#1578): SQL text only, no database.

The live test (``test_auto_publish_live.py``) proves the same rules on a
throwaway MySQL 8.4 as the restricted roles.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import re

from portfolio_utils.portfolio_db import (
    migrate_auto_publish as ma,
    migrate_policy_uniqueness as mpu,
)
from portfolio_utils.portfolio_db.policy import (
    auto_publish as ap,
    owner_policies as op,
)


def _ddl(name: str) -> str:
    return {t.name: t.ddl for t in ma.MIGRATION.tables}[name]


def _run(argv: list[str]) -> tuple[int, str]:
    lines: list[str] = []
    code = ma.run(argv, out=lines.append)
    return code, "\n".join(lines)


def test_requires_the_uniqueness_migration_and_targets_the_portfolio_db():
    assert ma.MIGRATION.requires == ((mpu.MIGRATION_NAME, mpu.MIGRATION_VERSION),)
    assert ma.MIGRATION.database == "openbb_portfolio"


def test_adds_ended_reason_guarded_and_nullable_nothing_destructive():
    ddl = _ddl("approval_policies.ended_reason")
    assert "ADD COLUMN ended_reason VARCHAR(40) NULL" in ddl
    guard = {t.name: t.guard for t in ma.MIGRATION.tables}[
        "approval_policies.ended_reason"
    ]
    assert guard is not None and guard[1] == ("approval_policies", "ended_reason")
    for t in ma.MIGRATION.tables:
        assert not re.search(r"\b(DROP|TRUNCATE|DELETE)\b", t.ddl), t.name
    # the longest reason the code writes fits the column
    reasons = [ap.ENDED_REVOKED, ap.ENDED_SUPERSEDED]
    reasons += [ap.PAUSE_PREFIX + e for e in ap.PAUSING]
    assert max(len(r) for r in reasons) <= 40


def test_auto_rows_need_an_explicit_account_and_start_open():
    ddl = _ddl(ma.INSERT_TRIGGER)
    assert "BEFORE INSERT ON approval_policies" in ddl
    assert "NEW.mode <> 'manual' AND NEW.account_id IS NULL" in ddl
    assert "NEW.effective_to IS NOT NULL OR NEW.ended_reason IS NOT NULL" in ddl


def test_updates_may_only_end_an_open_row_once():
    ddl = _ddl(ma.UPDATE_TRIGGER)
    assert "BEFORE UPDATE ON approval_policies" in ddl
    for col in ma.FROZEN_COLUMNS:
        assert f"NOT (OLD.{col} <=> NEW.{col})" in ddl
    assert "OLD.effective_to IS NOT NULL" in ddl
    assert "NEW.effective_to IS NULL OR NEW.ended_reason IS NULL" in ddl


def test_grants_are_column_scoped_and_least_privilege():
    code, text = _run(["--emit-grants=tables"])
    assert code == 0
    assert (
        "REVOKE IF EXISTS UPDATE ON openbb_portfolio.approval_policies FROM "
        "'pdp_owner_control';" in text
    )
    for role in ("pdp_owner_control", "pdp_reconciler"):
        assert (
            "GRANT UPDATE (effective_to, ended_reason) ON "
            f"openbb_portfolio.approval_policies TO '{role}';" in text
        )
    assert (
        "GRANT SELECT (id, owner_id, provider, approved_resources, revoked_at) ON "
        "openbb_portfolio.consent_policies TO 'pdp_reconciler';" in text
    )
    assert "DELETE" not in text and "GRANT OPTION" not in text and "*.*" not in text
    # no table-level UPDATE and no INSERT for the gate role
    assert not re.search(r"GRANT [^(]*\bINSERT\b[^;]*TO 'pdp_reconciler'", text)
    assert not re.search(r"GRANT UPDATE ON", text)


def test_code_only_updates_the_two_end_columns():
    for sql in (
        ap.SQL_END_POLICY,
        op.SQL_SUPERSEDE,
        op.SQL_REVOKE_VERSION,
        op.SQL_REVOKE_ALL,
    ):
        assert "SET effective_to = %s, ended_reason = %s WHERE" in sql
        assert "effective_to IS NULL" in sql


def test_dry_run_by_default_never_connects():
    def boom(*_a, **_k):
        raise AssertionError("dry run must not connect")

    lines: list[str] = []
    assert ma.run([], connect=boom, out=lines.append) == 0
    text = "\n".join(lines)
    assert "DRY RUN" in text.upper() and ma.UPDATE_TRIGGER in text


# ---- F5: ended_reason is a fixed vocabulary; only auto rows pause ----------------


def test_ended_reason_vocabulary_is_fixed_and_pause_is_auto_only():
    ddl = _ddl(ma.REASON_TRIGGER)
    assert "BEFORE UPDATE ON approval_policies" in ddl
    # the paused classes the trigger allows are exactly the gate's pausing classes
    assert set(ma.PAUSE_REASONS) == {ap.PAUSE_PREFIX + e for e in ap.PAUSING}
    assert set(ma.OWNER_REASONS) == {ap.ENDED_REVOKED, ap.ENDED_SUPERSEDED}
    for reason in (*ma.PAUSE_REASONS, *ma.OWNER_REASONS):
        assert f"'{reason}'" in ddl
    assert "OLD.mode NOT IN ('auto_within_tolerance', 'auto_source_cancellation')" in (
        ddl
    )
    # a pause check comes first, then anything outside the vocabulary is refused
    assert ddl.index("NEW.ended_reason IN ('paused:") < ddl.index(
        "NEW.ended_reason NOT IN ("
    )
    guard = {t.name: t.guard for t in ma.MIGRATION.tables}[ma.REASON_TRIGGER]
    assert guard is not None and guard[1] == (ma.REASON_TRIGGER,)


# ---- F3: no open auto row without an account may exist when applying ------------


class _Cur:
    def __init__(self, state: dict) -> None:
        self.state = state
        self._row = None

    def execute(self, sql, params=None):
        self.state["sql"].append(sql)
        if sql == "SELECT DATABASE()":
            self._row = ("openbb_portfolio",)
        elif sql.startswith("SELECT 1 FROM schema_migrations"):
            self._row = (1,) if params != (ma.MIGRATION_NAME, "1") else None
        elif sql == ma.SQL_OPEN_AUTO_WITHOUT_ACCOUNT:
            self._row = (self.state["unbound"],)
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


def _apply(unbound: int) -> tuple[dict, str]:
    state = {"sql": [], "unbound": unbound, "committed": False}
    lines: list[str] = []
    state["code"] = ma.run(
        ["--apply", "--yes"], connect=lambda _d: _Conn(state), out=lines.append
    )
    return state, "\n".join(lines)


def test_apply_refuses_while_open_auto_rows_lack_an_account():
    state, text = _apply(3)
    assert state["code"] == 2 and not state["committed"]
    assert "open_auto_policy_without_account: 3 row(s)" in text
    # nothing is ended or altered: the owner fixes the rows, then re-runs
    ddl = [s for s in state["sql"] if s.startswith(("ALTER", "CREATE TRIGGER"))]
    assert ddl == []
    assert not any(s.lstrip().upper().startswith("UPDATE") for s in state["sql"])
    assert "SELECT COUNT(*)" in ma.SQL_OPEN_AUTO_WITHOUT_ACCOUNT


def test_apply_proceeds_when_every_open_auto_row_names_an_account():
    state, _ = _apply(0)
    assert state["code"] == 0 and state["committed"]
    assert any(s.startswith("CREATE TRIGGER") for s in state["sql"])


def test_dry_run_shows_the_preflight_check_without_connecting():
    lines: list[str] = []
    assert ma.run([], connect=lambda _d: 1 / 0, out=lines.append) == 0
    text = "\n".join(lines)
    assert "open_auto_policy_without_account" in text
    assert ma.SQL_OPEN_AUTO_WITHOUT_ACCOUNT in text


def test_migrator_can_read_the_preflight_columns_before_apply():
    code, text = _run(["--emit-grants=roles"])
    assert code == 0
    assert (
        "GRANT SELECT (owner_id, account_id, mode, effective_to) ON "
        "openbb_portfolio.approval_policies TO 'pdp_migrator';" in text
    )

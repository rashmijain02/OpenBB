"""A consent revocation is set once (#1677): migration SQL text only, no database.

``test_consent_revocation_final_live.py`` proves the trigger on a throwaway
MySQL 8.4, together with the control-plane revocation it must not break.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_consent_revocation_final as mf,
    migrate_core as mc,
)


def _statements(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("--")]


def test_requires_core_and_has_no_phase_two_text():
    assert mf.MIGRATION.requires == ((mc.MIGRATION_NAME, mc.MIGRATION_VERSION),)
    assert mf.MIGRATION.database == "openbb_portfolio"
    assert mf.MIGRATION.table_grants is None


def test_before_update_trigger_refuses_any_change_once_set():
    (table,) = mf.MIGRATION.tables
    assert table.name == mf.UPDATE_TRIGGER == "trg_consent_policies_revoked_bu"
    assert table.ddl == (
        "CREATE TRIGGER trg_consent_policies_revoked_bu BEFORE UPDATE ON "
        "consent_policies FOR EACH ROW\n"
        "BEGIN\n"
        "    IF OLD.revoked_at IS NOT NULL AND NOT (OLD.revoked_at <=> "
        "NEW.revoked_at) THEN\n"
        "        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = "
        "'a consent revocation is final: revoked_at is set once';\n"
        "    END IF;\n"
        "END"
    )
    assert table.guard is not None and "information_schema.TRIGGERS" in table.guard[0]
    assert table.guard[1] == (mf.UPDATE_TRIGGER,)


def test_trigger_reads_only_revoked_at_and_the_definer_gets_it():
    body = mf.MIGRATION.tables[0].ddl.split("BEGIN", 1)[1]
    read = {
        tok.split(".", 1)[1].rstrip(")")
        for tok in body.replace("(", " ").split()
        if tok.startswith(("OLD.", "NEW."))
    }
    assert read == set(mf.TRIGGER_READ_COLUMNS) == {"revoked_at"}
    assert _statements(mf.roles_sql()) == [
        "CREATE ROLE IF NOT EXISTS 'pdp_migrator';",
        "GRANT SELECT (revoked_at) ON openbb_portfolio.consent_policies "
        "TO 'pdp_migrator';",
    ]


def test_control_plane_only_updates_revoked_at():
    """The trigger guards the one column the owner role may update."""
    assert mc.OWNER_COLUMN_UPDATES["consent_policies"] == ("revoked_at",)


def test_dry_run_prints_ddl_and_executes_nothing():
    def connect(_db):  # pragma: no cover - must not be called
        raise AssertionError("dry run connected")

    lines: list[str] = []
    assert mf.run([], connect=connect, out=lines.append) == 0
    text = "\n".join(lines)
    assert "dry run: nothing executed" in text
    assert f"CREATE TRIGGER {mf.UPDATE_TRIGGER}" in text


@pytest.mark.parametrize("db", ["openbb_fmp_cache_test", "openbb_snaptrade_cache"])
def test_refuses_other_targets(db):
    assert mf.run(["--database", db], out=lambda _s: None) == 2


def test_apply_aborts_without_the_core_migration():
    class Cur:
        def __init__(self):
            self.sql: list[str] = []
            self._one = None

        def execute(self, sql, args=None):
            self.sql.append(sql)
            self._one = ("openbb_portfolio",) if sql == "SELECT DATABASE()" else None

        def fetchone(self):
            return self._one

    class Conn:
        def __init__(self):
            self.cur = Cur()

        def cursor(self):
            return self.cur

        def commit(self):  # pragma: no cover - must not commit
            raise AssertionError

        def close(self):
            return None

    conn = Conn()
    code = mf.run(["--apply", "--yes"], connect=lambda _d: conn, out=lambda _s: None)
    assert code == 2
    assert not any(s.startswith("CREATE TRIGGER") for s in conn.cur.sql)
    assert _migrate.PORTFOLIO_DATABASE == "openbb_portfolio"

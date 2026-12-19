"""Opt-in live test: legacy owner-control table UPDATE is revoked (#1674).

Runs on the ``applied`` schemas of ``test_ddl_live_smoke.py`` (core, facts,
publication and the erasure/interval modules, all as ``pdp_migrator``, current
grant text) on a THROWAWAY MySQL 8.4. It re-creates a pre-#1611 database by
granting ``pdp_owner_control`` the legacy table-level ``UPDATE`` the first
``migrate_core`` emitted, shows the control plane could then clear a consent
revocation and move bindings and source links, applies
``migrate_owner_control_update_revoke`` twice and checks those rewrites are
refused (1142/1143) while the owner actions current code needs still work.
Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``,
loopback only, never port 3306, scratch schemas and users dropped afterwards).
All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass

import pytest
from portfolio_utils.portfolio_db import (
    _migrate,
    migrate_owner_control_update_revoke as mr,
)

from .test_ddl_live_smoke import (
    Schemas,
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _owner,
    _rejected,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration

ER_TABLEACCESS_DENIED = 1142
ER_COLUMNACCESS_DENIED = 1143
DENIED = (ER_TABLEACCESS_DENIED, ER_COLUMNACCESS_DENIED)
TABLES = mr.TABLES
# a bare UPDATE in a SHOW GRANTS privilege list; ``UPDATE (`col`)`` is a column grant
TABLE_UPDATE = re.compile(r"\bUPDATE\b(?!\s*\()")


@dataclass
class Rows:
    """Synthetic rows of two owners, and an owner-control user."""

    owner: str
    other: str
    other_account: str
    consent: str
    binding: str
    link: str
    user: tuple[str, str]


def _seed(s: Schemas) -> Rows:
    db = s.core_db
    admin = s.admin()
    try:
        owner = _owner(admin, db, "o1674a")
        other = _owner(admin, db, "o1674b")
        account = _account(admin, db, owner, _household(admin, db, owner, "h1"), "a1")
        other_account = _account(
            admin, db, other, _household(admin, db, other, "h2"), "a2"
        )
        consent, binding, link = _uid(), _uid(), _uid()
        _exec(
            admin,
            f"INSERT INTO `{db}`.consent_policies (id, owner_id, provider,"
            " policy_version, mode, approved_resources, approved_at, revoked_at)"
            " VALUES (%s,%s,'snaptrade','v1','personal_key_read_only','[]',"
            " NOW(6), NOW(6))",
            (consent, owner),
        )
        _exec(
            admin,
            f"INSERT INTO `{db}`.connector_bindings (id, owner_id, provider,"
            " secret_ref, state) VALUES (%s,%s,'snaptrade','ref-1674','ready')",
            (binding, owner),
        )
        _exec(
            admin,
            f"INSERT INTO `{db}`.account_source_links (id, owner_id, account_id,"
            " source_kind, source_key, link_state, effective_from, active_marker)"
            " VALUES (%s,%s,%s,'manual','manual:1674','included',NOW(6),1)",
            (link, owner, account),
        )
        user = _user_for(admin, s.cfg, s.tag, "owner_control")
        s.users.append(user[0])
    finally:
        admin.close()
    return Rows(owner, other, other_account, consent, binding, link, user)


def _forbidden(s: Schemas, r: Rows, n: int) -> list[tuple[str, tuple]]:
    """Rewrites only a table-level UPDATE allows (``n`` keeps values fresh)."""
    db = s.core_db
    return [
        # re-date and widen the consent (``revoked_at`` stays a column grant)
        (
            f"UPDATE `{db}`.consent_policies SET approved_at = NOW(6),"
            " approved_resources = %s WHERE id = %s",
            (f'["all-{n}"]', r.consent),
        ),
        # move a binding to another owner or provider
        (
            f"UPDATE `{db}`.connector_bindings SET owner_id = %s WHERE id = %s",
            (r.other if n % 2 else r.owner, r.binding),
        ),
        (
            f"UPDATE `{db}`.connector_bindings SET provider = %s WHERE id = %s",
            (f"p{n}", r.binding),
        ),
        # move a source link to another owner's account, change its source kind
        (
            f"UPDATE `{db}`.account_source_links SET owner_id = %s, account_id = %s"
            " WHERE id = %s",
            (r.other, r.other_account, r.link),
        ),
        (
            f"UPDATE `{db}`.account_source_links SET source_kind = %s WHERE id = %s",
            ("csv_import" if n % 2 else "csv_legacy", r.link),
        ),
    ]


def _as_owner_control(s: Schemas, r: Rows):
    conn = _connect(s.cfg, s.core_db, *r.user)
    conn.autocommit(True)
    return conn


def _owner_grants(s: Schemas) -> list[str]:
    admin = s.admin()
    try:
        rows = _exec(admin, f"SHOW GRANTS FOR '{s.tag}_pdp_owner_control'").fetchall()
    finally:
        admin.close()
    return [g[0] for g in rows if any(f".`{t}`" in g[0] for t in TABLES)]


def _privileges(grant: str) -> str:
    return grant.split(" ON ", 1)[0].removeprefix("GRANT ")


def _revoke(s: Schemas) -> None:
    """Owner phase 1, ``--apply`` as the migrator, owner phase 2."""
    admin = s.admin()
    try:
        for phase in ("roles", "tables"):
            lines: list[str] = []
            assert mr.run([f"--emit-grants={phase}"], out=lines.append) == 0
            for stmt in _scoped("\n".join(lines), s.tag, "openbb_portfolio", s.core_db):
                _exec(admin, stmt)
            if phase == "roles":
                scratch = dataclasses.replace(mr.MIGRATION, database=s.core_db)

                def connect(_db: str):
                    conn = _connect(s.cfg, s.core_db, *s.migrator)
                    conn.autocommit(False)
                    return conn

                out: list[str] = []
                code = _migrate.run_migration(
                    scratch, ["--apply", "--yes"], connect=connect, out=out.append
                )
                assert code == 0, out
    finally:
        admin.close()


def _assert_narrowed(s: Schemas, r: Rows, n: int) -> None:
    grants = _owner_grants(s)
    assert len(grants) == len(TABLES), grants
    for grant in grants:
        privs = _privileges(grant)
        assert not TABLE_UPDATE.search(privs), grant  # no table-level UPDATE
        # bindings: no INSERT on a post-#1678 core text (a legacy one keeps it)
        assert re.match(r"SELECT, (INSERT, )?UPDATE \(", privs), grant
    conn = _as_owner_control(s, r)
    try:
        for sql, args in _forbidden(s, r, n):
            _rejected(conn, sql, args, DENIED)
    finally:
        conn.close()


def _allowed_owner_actions(s: Schemas, r: Rows) -> None:
    """Run what the control plane and mapping repository do: still allowed."""
    db = s.core_db
    conn = _as_owner_control(s, r)
    try:
        cur = _exec(
            conn,
            f"UPDATE `{db}`.consent_policies SET revoked_at = NOW(6) WHERE id = %s",
            (r.consent,),
        )
        assert cur.rowcount == 1
        cur = _exec(
            conn,
            f"UPDATE `{db}`.connector_bindings SET state = 'disconnected',"
            " secret_ref = %s, disconnected_at = NOW(6) WHERE id = %s",
            (f"locked:{_uid()[:8]}", r.binding),
        )
        assert cur.rowcount == 1
        cur = _exec(
            conn,
            f"UPDATE `{db}`.account_source_links SET effective_to = NOW(6),"
            " link_state = 'superseded', active_marker = NULL WHERE id = %s",
            (r.link,),
        )
        assert cur.rowcount == 1
        # table-level INSERT and SELECT stay
        _exec(
            conn,
            f"INSERT INTO `{db}`.consent_policies (id, owner_id, provider,"
            " policy_version, mode, approved_resources, approved_at) VALUES"
            " (%s,%s,'snaptrade',%s,'personal_key_read_only','[]',NOW(6))",
            (_uid(), r.owner, f"v{_uid()[:6]}"),
        )
        found = _exec(
            conn,
            f"SELECT COUNT(*) FROM `{db}`.connector_bindings WHERE owner_id = %s",
            (r.owner,),
        ).fetchone()[0]
        assert int(found) >= 0
    finally:
        conn.close()


def test_legacy_owner_update_is_revoked_and_rerun_is_noop(applied: Schemas):
    s = applied
    r = _seed(s)
    # a database provisioned before #1611 (the first migrate_core text)
    admin = s.admin()
    try:
        for table in TABLES:
            _exec(
                admin,
                f"GRANT SELECT, INSERT, UPDATE ON `{s.core_db}`.{table} "
                f"TO '{s.tag}_pdp_owner_control'",
            )
    finally:
        admin.close()
    assert all(TABLE_UPDATE.search(_privileges(g)) for g in _owner_grants(s))
    # reverse check: the hole is real, every forbidden rewrite succeeds
    conn = _as_owner_control(s, r)
    try:
        for sql, args in _forbidden(s, r, 1):
            assert _exec(conn, sql, args).rowcount == 1, sql
    finally:
        conn.close()

    _revoke(s)
    _assert_narrowed(s, r, 2)
    grants = _owner_grants(s)

    # re-run: the REVOKE drops the column grants again (silently), the GRANT
    # restores them; --apply finds its version row
    _revoke(s)
    assert _owner_grants(s) == grants
    _assert_narrowed(s, r, 3)

    _allowed_owner_actions(s, r)


def test_revoke_is_noop_on_a_post_1611_database(applied: Schemas):
    s = applied
    r = _seed(s)
    before = _owner_grants(s)
    assert len(before) == len(TABLES), before
    assert not any(TABLE_UPDATE.search(_privileges(g)) for g in before), before
    _revoke(s)
    assert _owner_grants(s) == before
    _assert_narrowed(s, r, 4)
    _allowed_owner_actions(s, r)


def test_revoke_ignores_an_unknown_role(applied: Schemas):
    s = applied
    lines: list[str] = []
    assert mr.run(["--emit-grants=tables"], out=lines.append) == 0
    unknown = "pdp_never_created_1674"
    revokes = [ln for ln in "\n".join(lines).splitlines() if ln.startswith("REVOKE")]
    text = "\n".join(revokes).replace("'pdp_owner_control'", f"'{unknown}'")
    statements = _scoped(text, s.tag, "openbb_portfolio", s.core_db)
    assert len(statements) == len(TABLES)
    admin = s.admin()
    try:
        for stmt in statements:
            _exec(admin, stmt)  # warning only, no error
        found = _exec(
            admin,
            "SELECT COUNT(*) FROM mysql.user WHERE user = %s",
            (f"{s.tag}_{unknown}",),
        ).fetchone()[0]
        assert found == 0
    finally:
        admin.close()

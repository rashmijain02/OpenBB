"""Opt-in live test: the probe's G0 check reads real ``consent_policies`` rows (#1711).

Runs on the ``applied`` schemas of ``test_ddl_live_smoke.py`` on a THROWAWAY
MySQL 8.4, as a user holding only ``pdp_owner_control`` (the role the wizard
consent routes use). Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_*``, loopback only, never port 3306, scratch schemas and users
dropped afterwards). All data is synthetic. No SnapTrade call is made.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db.connector_control_mysql import (
    MySqlControlRepository,
)
from portfolio_utils.snaptrade import g0_consent

from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _offline,
    _owner,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)

pytestmark = pytest.mark.integration
_ALL = '["accounts", "balances", "positions", "transactions"]'


def _insert(s: Schemas, owner: str, *, version: str, gate: str | None, **kw) -> str:
    cid = _uid()
    admin = s.admin()
    try:
        _exec(
            admin,
            f"INSERT INTO `{s.core_db}`.consent_policies (id, owner_id, provider,"
            " policy_version, mode, approved_resources, approved_at, revoked_at,"
            " gate_ref) VALUES (%s,%s,'snaptrade',%s,'personal_key_read_only',"
            " %s, %s, %s, %s)",
            (
                cid,
                owner,
                version,
                kw.get("resources", _ALL),
                kw["approved_at"],
                kw.get("revoked_at"),
                gate,
            ),
        )
    finally:
        admin.close()
    return cid


def _store(s: Schemas, user: tuple[str, str]) -> MySqlControlRepository:
    def connect(_db: str):
        conn = _connect(s.cfg, s.core_db, *user)
        conn.autocommit(False)
        return conn

    repo = MySqlControlRepository(connect=connect, database="openbb_portfolio")
    repo.database = s.core_db
    return repo


def test_g0_check_against_real_consent_rows(applied: Schemas):
    s = applied
    admin = s.admin()
    try:
        owner = _owner(admin, s.core_db, "o1711")
        user = _user_for(admin, s.cfg, s.tag, "owner_control")
        s.users.append(user[0])
    finally:
        admin.close()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    naive = now.replace(tzinfo=None)
    current = g0_consent.G0_POLICY_VERSION
    ok = _insert(
        s, owner, version=current, gate=g0_consent.G0_GATE_REF, approved_at=naive
    )
    declined = _insert(
        s,
        owner,
        version="g0-declined",
        gate=g0_consent.G0_GATE_REF,
        approved_at=naive - timedelta(days=2),
        revoked_at=naive - timedelta(days=1),
    )
    expired = _insert(
        s,
        owner,
        version="g0-old",
        gate=g0_consent.G0_GATE_REF,
        approved_at=naive - timedelta(days=400),
    )
    stale = _insert(
        s,
        owner,
        version="g0-prev",
        gate=g0_consent.G0_GATE_REF,
        approved_at=naive - timedelta(days=3),
    )
    narrow = _insert(
        s,
        owner,
        version="g0-narrow",
        gate=g0_consent.G0_GATE_REF,
        approved_at=naive,
        resources='["positions"]',
    )
    store = _store(s, user)
    probe_reads = ("accounts", "balances", "positions", "transactions")

    other = _uid()
    result = g0_consent.verify_g0_consent(
        store,
        owner,
        current,
        now=now + timedelta(seconds=1),
        required_resources=probe_reads,
    )
    assert result.policy_version == current
    # (owner, version, policy version treated as current) -> reason
    cases = [
        (owner, "g0-missing", "g0-missing", "unknown_record"),
        (other, current, current, "unknown_record"),  # another owner's lookup
        (owner, "g0-declined", "g0-declined", "declined_or_revoked"),
        (owner, "g0-old", "g0-old", "consent_expired"),
        (owner, "g0-prev", current, "stale_policy_version"),
        (owner, "g0-narrow", "g0-narrow", "resource_not_approved"),
    ]
    ids = {ok, declined, expired, stale, narrow}
    for who, version, policy, reason in cases:
        with pytest.raises(g0_consent.G0ConsentRefused) as info:
            g0_consent.verify_g0_consent(
                store,
                who,
                version,
                now=now,
                required_resources=probe_reads,
                policy_version=policy,
            )
        assert info.value.reason == reason
        assert not any(i in str(info.value) for i in ids | {owner})

"""Opt-in live test: legacy import -> csv_legacy generations -> readers (#1625).

Same gating and throwaway-server rules as ``test_snapshot_publisher_live.py``
(``PDP_DDL_SMOKE_*``, loopback only, never port 3306, scratch schemas dropped
afterwards). The legacy import runs as a user holding only the emitted
``pdp_legacy_importer`` grants, the generations step as a user holding only
the emitted ``pdp_legacy_publisher`` grants, and every reader as a user holding
only ``pdp_reader``. Nothing monkeypatches ``PUBLISHABLE_SOURCES`` or
``COMPLETE``. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import uuid
from datetime import datetime

import pymysql
import pytest
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.pm import canonical, drift, rebalance, rollup
from portfolio_utils.pm.widgets import render
from portfolio_utils.portfolio_db import (
    legacy_import as li,
    rebuild_verifier as rv,
)
from portfolio_utils.portfolio_db.publish import (
    legacy_generations as lg,
    snapshots as sp,
)

from ..pm.test_rollup import publish as publish_config
from .test_ddl_live_smoke import (
    Schemas,
    _connect,
    _exec,
    _offline,
    _scoped,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_legacy_import_live import KEY, SNAP, legacy
from .test_rebuild_verifier_live import Verifier, _tamper, verifier
from .test_snapshot_publisher_live import World, cand, pos, world

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 2, 12, 0, 0)
LABEL = "Individual - TOD (X12345678)"  # the seeded legacy account


def _owner_label(w: World) -> str:
    return _exec(
        w.admin(), "SELECT label FROM owners WHERE id = %s", (w.owner,)
    ).fetchone()[0]


def _grant(w: World, text: str) -> None:
    for stmt in _scoped(text, w.s.tag, "openbb_portfolio", w.s.core_db):
        _exec(w.admin(), stmt)


@pytest.fixture
def roles(world: World, legacy):
    """Create importer and legacy-publisher users with only the emitted grants."""
    legacy_name, _ = legacy
    _grant(world, li.grants_sql(legacy_name))
    _grant(world, lg.grants_sql())
    importer = _user_for(world.admin(), world.s.cfg, world.s.tag, "legacy_importer")
    publisher = _user_for(world.admin(), world.s.cfg, world.s.tag, "legacy_publisher")
    world.s.users += [importer[0], publisher[0]]
    try:
        yield importer, publisher
    finally:
        _exec(world.admin(), f"DROP ROLE IF EXISTS '{world.s.tag}_{lg.ROLE}'")


def _import(w: World, legacy_name: str, importer) -> li.Report:
    lconn = _connect(w.s.cfg, None, *importer)
    wconn = _connect(w.s.cfg, w.s.core_db, *importer)
    wconn.autocommit(False)
    try:
        return li.run_import(
            li.LegacyReader(lconn, legacy_name),
            wconn,
            owner_label=_owner_label(w),
            account_key=KEY,
        )
    finally:
        lconn.close()
        wconn.close()


def _publish(w: World, publisher, *, apply=True, **kw) -> lg.LegacyPublishReport:
    conn = _connect(w.s.cfg, w.s.core_db, *publisher)
    conn.autocommit(False)
    try:
        return lg.publish_legacy_positions(
            conn, w.owner, apply=apply, database=w.s.core_db, **kw
        )
    finally:
        conn.close()


def _legacy_chain(w: World) -> list[tuple]:
    return _exec(
        w.admin(),
        "SELECT g.generation_no, g.effective_marker, s.source_kind, s.completeness,"
        " g.superseded_at IS NOT NULL FROM canonical_generations g JOIN"
        " account_snapshots s ON s.id = g.snapshot_id WHERE g.owner_id = %s"
        " AND s.source_kind = 'csv_legacy' ORDER BY g.generation_no",
        (w.owner,),
    ).fetchall()


def _source(w: World) -> canonical.CanonicalPositions:
    return canonical.CanonicalPositions(
        SqlTarget("live", w.reader_conn, "mysql"), w.owner, clock=lambda: NOW
    )


def _add_later_position(lconn) -> None:
    _exec(
        lconn,
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol,"
        " quantity, current_value) VALUES (%s,%s,'CCC','3.0000','30.0000')",
        (datetime(2026, 2, 5, 10, 0, 0), LABEL),
    )
    lconn.commit()


def test_import_then_publish_reaches_the_canonical_readers(
    world: World, legacy, roles, tmp_path
):
    """Acceptance 1, 3, 4: restricted roles, real data path, no monkeypatching."""
    w = world
    legacy_name, _ = legacy
    importer, publisher = roles
    assert _import(w, legacy_name, importer).written["Portfolio_Positions"]
    assert _source(w).read("2026-12-02").provenance.cache_state == "miss"

    dry = _publish(w, publisher, apply=False)
    assert dry.outcomes == {lg.PUBLISHED: 1}
    assert _legacy_chain(w) == ()  # a dry run writes nothing

    assert _publish(w, publisher).outcomes == {lg.PUBLISHED: 1}
    assert _legacy_chain(w) == ((1, 1, "csv_legacy", "legacy_unverified", 0),)
    assert _publish(w, publisher).outcomes == {lg.ALREADY_CURRENT: 1}  # exactly once
    intervals = _exec(
        w.admin(),
        "SELECT COUNT(*) FROM canonical_generation_intervals WHERE owner_id = %s"
        " AND in_force_to IS NULL",
        (w.owner,),
    ).fetchone()[0]
    assert intervals == 1

    got = _source(w).read("2026-12-02")
    cov = got.provenance.coverage
    assert len(cov) == 1 and cov[0]["cash"] == "legacy_positions"
    assert cov[0]["completeness"] == "legacy_unverified"
    assert got.provenance.source == "csv_legacy" and got.provenance.blocking
    assert {p.symbol for p in got.positions} == {"AAA", "BBB"}

    # PM, advisor and reporting readers over the same live source
    cfg = sandbox_target(str(tmp_path / "legacy.sqlite"))
    publish_config(cfg)
    params = {"as_of": "2026-12-02", "household_id": "synthetic-household"}
    with rollup.use_canonical(_source(w)):
        pm_doc = render(cfg, "rollup", params)
        _inputs, advisor = drift.compute(cfg, params)
        report = rollup.compute(cfg, as_of="2026-12-02")
        proposal = rebalance.proposal(cfg, params)
    for doc_cov in (
        pm_doc["provenance"]["coverage"],
        advisor.provenance.as_dict()["coverage"],
        report.as_dict()["provenance"]["coverage"],
    ):
        assert [c["cash"] for c in doc_cov] == ["legacy_positions"]
    # acceptance 4: drift and rebalance stay blocked on a legacy read
    assert advisor.provenance.blocking
    assert proposal["status"] == "unknown"
    assert proposal["cache_state"] == "partial"


def test_reimport_supersedes_the_previous_legacy_generation_atomically(
    world: World, legacy, roles
):
    """Acceptance 2: one effective generation, old retired in the same txn."""
    w = world
    legacy_name, lconn = legacy
    importer, publisher = roles
    _import(w, legacy_name, importer)
    _publish(w, publisher)
    _add_later_position(lconn)
    _import(w, legacy_name, importer)

    def boom(stage: str) -> None:
        if stage == "generation":
            raise RuntimeError("injected fault")

    with pytest.raises(RuntimeError):
        _publish(w, publisher, fault=boom)
    # rolled back: the first generation is still the only effective one
    assert _legacy_chain(w) == ((1, 1, "csv_legacy", "legacy_unverified", 0),)

    assert _publish(w, publisher).outcomes == {lg.PUBLISHED: 1}
    chain = _legacy_chain(w)
    assert chain == (
        (1, None, "csv_legacy", "legacy_unverified", 1),
        (2, 1, "csv_legacy", "legacy_unverified", 0),
    )
    got = _source(w).read("2026-12-02")
    assert {p.symbol for p in got.positions} == {"CCC"}
    assert got.provenance.coverage[0]["generation_no"] == 2


def test_never_touches_a_chain_another_source_wrote(world: World, legacy, roles):
    """A SnapTrade/CSV generation in the chain wins; legacy never replaces it."""
    w = world
    legacy_name, _ = legacy
    importer, publisher = roles
    _import(w, legacy_name, importer)
    account = _exec(
        w.admin(),
        "SELECT DISTINCT account_id FROM account_snapshots WHERE owner_id = %s"
        " AND source_kind = 'csv_legacy'",
        (w.owner,),
    ).fetchone()[0]
    w.link(account)
    w.publish(cand(w, [pos(w.inst[0], "1", "10")], account_id=account))
    assert _publish(w, publisher).outcomes == {lg.NON_LEGACY_CHAIN: 1}
    assert _legacy_chain(w) == ()


def test_legacy_publisher_role_is_narrow(world: World, legacy, roles):
    """No DELETE, no fact rows, no decisions, no legacy schema."""
    w = world
    legacy_name, _ = legacy
    _importer, publisher = roles
    conn = _connect(w.s.cfg, None, *publisher)
    for sql in (
        f"SELECT market_value FROM `{w.s.core_db}`.position_snapshots",
        f"SELECT candidate_sha256 FROM `{w.s.core_db}`.account_snapshots",
        f"DELETE FROM `{w.s.core_db}`.canonical_generations",
        f"UPDATE `{w.s.core_db}`.canonical_generations SET generation_no = 9",
        f"SELECT * FROM `{w.s.core_db}`.reconciliation_decisions",
        f"SELECT * FROM `{legacy_name}`.Portfolio_Positions",
        f"INSERT INTO `{w.s.core_db}`.account_snapshots (id) VALUES ('x')",
    ):
        with pytest.raises(pymysql.MySQLError) as info:
            _exec(conn, sql)
        assert info.value.args[0] in (1142, 1143, 1044), sql
    conn.close()


def _legacy_account(w: World) -> str:
    return _exec(
        w.admin(),
        "SELECT DISTINCT account_id FROM account_snapshots WHERE owner_id = %s"
        " AND source_kind = 'csv_legacy'",
        (w.owner,),
    ).fetchone()[0]


@pytest.mark.parametrize(
    ("completeness", "adapter"),
    [("partial", "legacy_import/1"), ("legacy_unverified", None)],
    ids=["planted-partial", "no-importer-marker"],
)
def test_planted_legacy_snapshot_is_never_published(
    world: World, legacy, roles, completeness, adapter
):
    """Review finding 2: a newer csv_legacy row the importer did not write.

    Planted by a role holding INSERT on account_snapshots (the importer's own
    user here); it is newer than the real one, so it is the candidate, and it
    is refused: nothing is published, not even the older genuine snapshot.
    """
    w = world
    legacy_name, _ = legacy
    importer, publisher = roles
    _import(w, legacy_name, importer)
    account = _legacy_account(w)
    plant = _connect(w.s.cfg, w.s.core_db, *importer)
    _exec(
        plant,
        "INSERT INTO account_snapshots (id, owner_id, account_id, resource,"
        " source_kind, valid_as_of, observed_at, completeness, row_count,"
        " candidate_sha256, source_ref, adapter_version) VALUES"
        " (%s,%s,%s,'positions','csv_legacy',%s,%s,%s,0,%s,'legacy:planted',%s)",
        (
            str(uuid.uuid4()),
            w.owner,
            account,
            NOW,
            NOW,
            completeness,
            uuid.uuid4().hex * 2,
            adapter,
        ),
    )
    plant.commit()
    plant.close()
    assert _publish(w, publisher).outcomes == {lg.NOT_UNVERIFIED: 1}
    assert _legacy_chain(w) == ()


def test_verifier_answers_legacy_unverified_and_detects_tamper(
    world: World, legacy, roles, verifier: Verifier
):
    """Review finding 1: a legacy generation is not a tamper ``mismatch``."""
    w = world
    legacy_name, _ = legacy
    importer, publisher = roles
    _import(w, legacy_name, importer)
    assert _publish(w, publisher).outcomes == {lg.PUBLISHED: 1}
    account = _legacy_account(w)
    out = verifier.verify("positions", 1, account=account)
    assert out.status == rv.STATUS_LEGACY_UNVERIFIED, out.as_dict()
    assert out.mismatches == []
    assert out.checks["snapshot.candidate_sha256"] == rv.NOT_REBUILDABLE
    snapshot = out.snapshot_id
    # documented limit: a changed fact value is not detectable on a legacy row,
    # so the answer stays legacy_unverified (never match)
    _tamper(
        w,
        "position_snapshots",
        "UPDATE position_snapshots SET units = units + 1 WHERE snapshot_id = %s",
        (snapshot,),
    )
    assert verifier.verify("positions", 1, account=account).status == (
        rv.STATUS_LEGACY_UNVERIFIED
    )
    _tamper(
        w,
        "account_snapshots",
        "UPDATE account_snapshots SET adapter_version = 'snaptrade-adapter/1'"
        " WHERE id = %s",
        (snapshot,),
    )
    out = verifier.verify("positions", 1, account=account)
    assert out.status == rv.STATUS_MISMATCH, out.as_dict()
    assert out.mismatches == ["legacy.adapter_version"]

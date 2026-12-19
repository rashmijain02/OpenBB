"""Advisor readers over accepted canonical generations (#1573, FS-032).

PRD 12.2 Advisor rows, FR-036, FR-049, US-04, AT-26, AT-30, SC-004, plus the
two #1572 review follow-ups (America/New_York month-end bucketing; CSV imports
with balances carry a batch id). Synthetic fixtures only: the canonical store
is a SQLite stand-in for ``openbb_portfolio`` and the register is the #1496
sandbox household. No MySQL, SnapTrade, broker or network access.
"""

# ruff: noqa: D101,D102,D103,F811,S608
# pylint: disable=redefined-outer-name,missing-function-docstring,unused-import

from __future__ import annotations

import ast
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard import (
    account_value as av,
    advisor_canonical as ac,
    networth,
    report_exports,
    widgets,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from .test_networth_1496 import (  # noqa: F401  (pytest fixtures)
    AS_OF,
    AUTH,
    BROKERAGE,
    ROTH,
    household,
    wizard,
)


@pytest.fixture(autouse=True)
def _offline(request, monkeypatch):
    """FS-006 socket block + temp HOME + dead DB; the flag is off unless set."""
    request.getfixturevalue("isolated_network_and_db")
    monkeypatch.delenv(ac.ENABLE_ENV, raising=False)


OWNER = "owner-1"
NOW = datetime(2026, 11, 29, 10, 0, 0)  # 13 h after the retrieval: fresh
DDL = (
    "CREATE TABLE canonical_generations (id TEXT, owner_id TEXT, account_id TEXT, "
    "resource TEXT, generation_no INTEGER, snapshot_id TEXT, effective_marker INT)",
    "CREATE TABLE account_snapshots (id TEXT, owner_id TEXT, source_kind TEXT, "
    "completeness TEXT, row_count INT, valid_as_of TEXT, observed_at TEXT, "
    "source_ref TEXT)",
    "CREATE TABLE accounts (id TEXT, owner_id TEXT, legacy_label TEXT, "
    "masked_label TEXT, lifecycle TEXT)",
    "CREATE TABLE position_snapshots (owner_id TEXT, snapshot_id TEXT, "
    "instrument_id TEXT, currency TEXT, market_value TEXT, market_value_state TEXT, "
    "cash_equivalent INT, counted_in_cash TEXT)",
    "CREATE TABLE balances (owner_id TEXT, snapshot_id TEXT, component TEXT, "
    "currency TEXT, amount TEXT, amount_state TEXT, sign_convention TEXT)",
    "CREATE TABLE compat_portfolio_positions (owner_id TEXT, generation_id TEXT, "
    "symbol TEXT, current_value TEXT, current_value_state TEXT, currency TEXT, "
    "counted_in_cash TEXT)",
)
# one SnapTrade retrieval, 21:00 UTC on Nov 28 (16:00 ET)
TS = "2026-11-28 21:00:00"
STOCKS = ("VTI", "100000.00", 0, "no")
SWEEP = ("CORE", "2500.00", 1, "yes")


@dataclass
class G:  # one effective generation of one account
    account: str
    label: str | None
    resource: str
    rows: list
    kind: str = "snaptrade"
    completeness: str = "complete"
    valid: str = TS
    ref: str = "batch:0001"


def positions(account="a1", label=BROKERAGE, rows=None, **kw) -> G:
    return G(
        account, label, "positions", [STOCKS, SWEEP] if rows is None else rows, **kw
    )


def balances(account="a1", label=BROKERAGE, rows=None, **kw) -> G:
    return G(
        account,
        label,
        "balances",
        [("cash", "2500.00")] if rows is None else rows,
        **kw,
    )


def store(tmp_path: Path, gens: list[G], rules=()) -> SqlTarget:
    """``rules``: source_precedence rows; ``None`` leaves the table out."""
    path = str(tmp_path / "canonical.sqlite")
    conn = sqlite3.connect(path)
    for ddl in DDL:
        conn.execute(ddl)
    if rules is not None:
        conn.execute(
            "CREATE TABLE source_precedence (owner_id TEXT, account_id TEXT, "
            "resource TEXT, preferred_source_kind TEXT, effective_from TEXT, "
            "effective_to TEXT)"
        )
        for row in rules:
            conn.execute(
                "INSERT INTO source_precedence VALUES (?,?,?,?,?,?)", (OWNER, *row)
            )
    for n, g in enumerate(gens):
        gid, snap = f"g{n}", f"s{n}"
        conn.execute(
            "INSERT INTO canonical_generations VALUES (?,?,?,?,?,?,?)",
            (gid, OWNER, g.account, g.resource, 1, snap, 1),
        )
        conn.execute(
            "INSERT INTO account_snapshots VALUES (?,?,?,?,?,?,?,?)",
            (snap, OWNER, g.kind, g.completeness, len(g.rows), g.valid, g.valid, g.ref),
        )
        if not conn.execute(
            "SELECT 1 FROM accounts WHERE id = ?", (g.account,)
        ).fetchone():
            conn.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?)",
                (g.account, OWNER, g.label, f"masked-{g.account}", "active"),
            )
        for row in g.rows:
            if g.resource == "positions":
                iid, value, cash_eq, counted = row
                conn.execute(
                    "INSERT INTO position_snapshots VALUES (?,?,?,?,?,?,?,?)",
                    (OWNER, snap, iid, "USD", value, "value", cash_eq, counted),
                )
                conn.execute(
                    "INSERT INTO compat_portfolio_positions VALUES (?,?,?,?,?,?,?)",
                    (OWNER, gid, iid, value, "value", "USD", counted),
                )
            else:
                comp, amount = row
                conn.execute(
                    "INSERT INTO balances VALUES (?,?,?,?,?,?,?)",
                    (OWNER, snap, comp, "USD", amount, "value", "asset_positive"),
                )
    conn.commit()
    conn.close()
    return SqlTarget("canonical-sandbox", lambda: sqlite3.connect(path), "sqlite")


@dataclass(frozen=True)
class Rule:
    preferred_source: str


class Prefer:
    """Duck-typed precedence (``lookup(account, resource, day)``)."""

    def __init__(self, family: str) -> None:
        self.family = family

    def lookup(self, account_id, resource, day):  # noqa: ARG002
        return Rule(self.family)


def reader(tmp_path, gens, precedence=None, rules=()) -> ac.AdvisorCanonical:
    source = pm_canonical.CanonicalPositions(
        store(tmp_path, gens, rules), OWNER, clock=lambda: NOW
    )
    return ac.AdvisorCanonical(source, precedence)


def line(result: networth.NetWorth, label: str) -> networth.Line:
    return {x.label: x for x in result.lines}[label]


# -- #1572 follow-up 1: month-end in America/New_York -----------------------------------
def test_month_end_buckets_a_late_evening_retrieval_on_its_new_york_day() -> None:
    # 02:00 UTC on Dec 1 is 21:00 ET on Nov 30: a Nov 30 fact, not "no facts"
    late = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    facts = av.SourceFacts(
        "snaptrade",
        balances_as_of=late,
        balances=(
            av.BalanceFact("net_value", "USD", Amount(FieldState.VALUE, Decimal("10"))),
        ),
        net_value_verified=True,
    )
    out = av.resolve([facts], date(2026, 11, 30))
    assert out.total == Decimal("10") and out.data_date == date(2026, 11, 30)
    # and the Nov 30 bucket in history sees it too
    assert networth.month_ends(date(2026, 11, 30), 1) == [date(2026, 11, 30)]


# -- generation list -> broker facts ------------------------------------------------------
def test_accepted_generations_value_the_account_once(tmp_path, household) -> None:
    adv = reader(tmp_path, [positions(), balances()], Prefer("snaptrade"))
    read = adv.read(AS_OF)
    assert set(read.broker) == {BROKERAGE} and read.cache_state == "hit"
    plain = networth.compute(household.target, AS_OF)
    result = networth.compute(household.target, AS_OF, broker=read.broker)
    got = line(result, BROKERAGE)
    # cash 2,500 + VTI 100,000; the sweep counted_in_cash=yes is not added again
    assert (got.value, got.source, got.method) == (102500.0, "snaptrade", "components")
    assert got.excluded_sources == ("csv_legacy",)
    assert round(result.net_worth - plain.net_worth, 2) == round(102500.0 - 160000.0, 2)


def test_default_precedence_keeps_csv_and_counts_the_account_once(
    tmp_path, household
) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    plain = networth.compute(household.target, AS_OF)
    result = networth.compute(household.target, AS_OF, broker=read.broker)
    assert result.net_worth == plain.net_worth  # never CSV + API for one account
    assert line(result, BROKERAGE).excluded_sources == ("snaptrade",)


def test_csv_import_with_balances_shares_its_batch(tmp_path, household) -> None:
    # #1572 follow-up 2: one CSV import, balances and positions written at
    # different instants of one batch, must not be blocked as mixed_as_of
    gens = [
        positions(kind="csv_import", valid="2026-11-29 15:00:00", ref="import:7"),
        balances(kind="csv_import", valid="2026-11-29 15:00:05", ref="import:7"),
    ]
    read = reader(tmp_path, gens).read(AS_OF)
    facts = read.broker[BROKERAGE].facts[0]
    assert facts.balances_batch == facts.holdings_batch == "import:7"
    got = line(networth.compute(household.target, AS_OF, broker=read.broker), BROKERAGE)
    assert (got.value, got.source, got.blockers) == (102500.0, "csv_import", ())


def test_account_without_an_approved_mapping_is_not_valued(tmp_path, household) -> None:
    gens = [positions(), balances(), positions("a9", None), balances("a9", None)]
    read = reader(tmp_path, gens).read(AS_OF)
    assert set(read.broker) == {BROKERAGE} and read.unmapped == 1
    assert read.lineage()["unmapped_accounts"] == 1


def test_partial_generation_is_never_valued_as_complete(tmp_path) -> None:
    read = reader(tmp_path, [positions(completeness="partial"), balances()]).read(AS_OF)
    facts = read.broker[BROKERAGE].facts[0]
    assert facts.holdings is None and read.unverified == 1
    assert read.cache_state == "partial"


def test_as_of_before_first_snapshot_says_no_historical_snapshot(
    tmp_path, household
) -> None:
    early = date(2026, 11, 1)
    read = reader(tmp_path, [positions(), balances()], Prefer("snaptrade")).read(early)
    assert read.cache_state == ac.NO_HISTORICAL_SNAPSHOT
    got = line(networth.compute(household.target, early, broker=read.broker), BROKERAGE)
    assert (got.value, got.status, got.blockers) == (
        None,
        "unknown",
        ("no_historical_snapshot",),
    )


def test_unreadable_store_is_unavailable_not_empty(tmp_path) -> None:
    def boom():
        raise OSError("down")

    source = pm_canonical.CanonicalPositions(SqlTarget("x", boom, "sqlite"), OWNER)
    read = ac.AdvisorCanonical(source).read(AS_OF)
    assert read.cache_state == "unavailable" and read.broker == {}


# -- privacy and lineage ----------------------------------------------------------------
def test_payloads_carry_source_as_of_coverage_and_private_no_model(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    rows = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    assert rows[0][ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
    assert (rows[0]["source"], rows[0]["as_of"], rows[0]["cache_state"]) == (
        "snaptrade",
        "2026-11-28",
        "hit",
    )
    assert rows[0]["provenance"]["coverage"][0]["completeness"] == "complete"
    fig = ac.label_figure({"data": []}, read)
    assert (
        fig["provenance"][ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
    )
    assert ac.label_markdown("x", read).startswith(ai_privacy.TEXT_MARKER)


def test_ai_context_is_status_and_counts_only(tmp_path, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="portfolio_utils.import_wizard")
    read = reader(tmp_path, [positions(), balances(), positions("a9", None)]).read(
        AS_OF
    )
    ctx = ac.ai_context(read)
    text = json.dumps(ctx)
    assert set(ctx) == {"canonical_state", "as_of", "account_counts"}
    for secret in ("100000", "2500", "VTI", "Brokerage", "****", "a1", "snaptrade"):
        assert secret not in text
        assert secret not in caplog.text
    assert ctx["account_counts"]["unmapped"] == 1


def test_reader_never_imports_the_worker_adapter() -> None:
    tree = ast.parse(Path(ac.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("portfolio_utils.snaptrade.")
            assert node.module != "portfolio_utils.snaptrade"
        if isinstance(node, ast.Import):
            assert not any(
                a.name.startswith("portfolio_utils.snaptrade") for a in node.names
            )


# -- routes -------------------------------------------------------------------------------
PATHS = (
    "/advisor/networth/kpis",
    "/advisor/networth/history",
    "/advisor/accounts/coverage",
    "/advisor/accounts/health",
)


def test_flag_off_routes_and_manifest_are_unchanged(household, monkeypatch) -> None:
    # #1692: "off" is now the explicit legacy fallback (unset is canonical
    # whenever PDP settings exist, see test_advisor_canonical_default_1692)
    monkeypatch.setenv(ac.ENABLE_ENV, "legacy")
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    kpis = client.get(PATHS[0], params=params, headers=AUTH)
    expected = networth.kpi_cards(networth.compute(household.target, AS_OF))
    assert kpis.content == JSONResponse(jsonable_encoder(expected)).body
    hist = client.get(PATHS[1], params=params, headers=AUTH)
    expected = networth.history_figure(networth.history(household.target, AS_OF))
    assert hist.content == JSONResponse(jsonable_encoder(expected)).body
    for path in PATHS:
        body = client.get(path, params=params, headers=AUTH).text
        assert ai_privacy.PRIVATE_NO_MODEL not in body
    manifest = widgets.widgets_manifest()
    assert not any(manifest[w].get("disableRetrievalForCopilot") for w in ac.WIDGET_IDS)


def test_flag_on_but_unconfigured_is_503_never_a_csv_fallback(
    household, monkeypatch
) -> None:
    monkeypatch.setenv(ac.ENABLE_ENV, "1")
    for name in ("PDP_READ_API_OWNER_ID", "PDP_PORTFOLIO_DB_HOST"):
        monkeypatch.delenv(name, raising=False)
    client = TestClient(create_app(household))
    for path in PATHS:
        assert client.get(path, headers=AUTH).status_code == 503


def test_flag_on_routes_value_from_canonical_and_are_private(
    tmp_path, household, monkeypatch
) -> None:
    adv = reader(tmp_path, [positions(), balances()], Prefer("snaptrade"))
    monkeypatch.setenv(ac.ENABLE_ENV, "1")
    monkeypatch.setattr(ac, "from_env", lambda env=None: adv)
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    cards = client.get(PATHS[0], params=params, headers=AUTH).json()
    cov = {c["account"]: c for c in cards[0]["coverage"]}
    assert cov[BROKERAGE]["source"] == "snaptrade"
    assert all(c[ai_privacy.CLASSIFICATION_KEY] == "private_no_model" for c in cards)
    assert cards[0]["provenance"]["cache_state"] == "hit"
    fig = client.get(PATHS[1], params=params, headers=AUTH).json()
    assert fig["provenance"]["source"] == "snaptrade"
    text = client.get(PATHS[2], params=params, headers=AUTH).text
    assert ai_privacy.TEXT_MARKER in text and "Connected source" in text
    health = client.get(PATHS[3], params=params, headers=AUTH).json()
    assert all(h[ai_privacy.CLASSIFICATION_KEY] == "private_no_model" for h in health)
    manifest = widgets.widgets_manifest()
    assert all(manifest[w]["disableRetrievalForCopilot"] for w in ac.WIDGET_IDS)


# -- exports (FR-049) ---------------------------------------------------------------------
def test_export_preview_and_file_carry_lineage(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    labelled = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    run = {"report_id": "r1", "view": "networth", "as_of": "2026-11-30"}
    spec = report_exports.VIEWS["networth"]
    catalog = {w: {"endpoint": f"e/{w}", "name": w} for w in spec.widgets}
    secs = report_exports.sections(run, catalog, lambda ep, p: labelled)
    assert secs[0]["lineage"] == {
        "source": "snaptrade",
        "as_of": "2026-11-28",
        "cache_state": "hit",
        # #1624: the generations read and their coverage (no amounts)
        "generation_ids": "g0, g1",
        "coverage": "Brokerage ****0001 (balances_completeness=complete, "
        "balances_generation_no=1, cash=present, completeness=complete, "
        "generation_no=1)",
        ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
    }
    preview = report_exports.preview_markdown(
        {**run, "report_type": "x", "inputs": 1, "unresolved": 0}, secs
    )
    assert "Lineage: source: snaptrade" in preview
    data = report_exports.render("csv", {"title": "t"}, secs).decode()
    assert "_lineage.privacy_classification,private_no_model" in data
    # CSV-only rows: no lineage key, the section is exactly as before
    csv_rows = [{"a": 1, "source": "Fidelity history", "as_of": "2026-11-30"}]
    plain = report_exports.sections(run, catalog, lambda ep, p: csv_rows)
    assert "lineage" not in plain[0]
    assert "Lineage" not in report_exports.render("md", {"title": "t"}, plain).decode()


# -- review fixes (#1573 FIX FIRST) ---------------------------------------------------
def _route_paths_calling(module, name: str) -> set[str]:
    """Paths of ``@app.get`` routes whose body calls ``<x>.<name>(...)``."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    out = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        calls = any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == name
            for n in ast.walk(fn)
        )
        for dec in fn.decorator_list:
            if (
                calls
                and isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "get"
            ):
                out.add(dec.args[0].value.lstrip("/"))
    return out


def test_every_widget_that_reads_the_advisor_views_disables_ai() -> None:
    from portfolio_utils.import_wizard import export_routes  # noqa: PLC0415

    readers = _route_paths_calling(export_routes, "sections")
    assert readers == {"advisor/reports/preview"}  # a new one must be reviewed
    manifest = widgets.widgets_manifest()
    reading = [w for w, spec in manifest.items() if spec.get("endpoint") in readers]
    assert reading == ["adv_rep_preview"]
    for wid in reading:
        assert manifest[wid]["disableRetrievalForCopilot"] is True, wid
    # the other report/export widgets show ids, states and counts, no view rows
    others = {
        w
        for w, spec in manifest.items()
        if str(spec.get("endpoint", "")).startswith("advisor/reports/")
    } - set(reading)
    assert others == {"adv_rep_approvals", "adv_rep_list", "adv_rep_manifest"}


def test_preview_of_canonical_rows_is_classified_text(tmp_path) -> None:
    read = reader(tmp_path, [positions(), balances()]).read(AS_OF)
    run = {"report_id": "r1", "view": "networth", "as_of": "2026-11-30"}
    spec = report_exports.VIEWS["networth"]
    catalog = {w: {"endpoint": f"e/{w}", "name": w} for w in spec.widgets}
    meta = {**run, "report_type": "x", "inputs": 1, "unresolved": 0}
    rows = ac.label_rows([{"label": "Net worth", "value": 1.0}], read)
    secs = report_exports.sections(run, catalog, lambda ep, p: rows)
    assert report_exports.preview_markdown(meta, secs).startswith(
        ai_privacy.TEXT_MARKER
    )
    plain = report_exports.sections(run, catalog, lambda ep, p: [{"a": 1}])
    assert ai_privacy.TEXT_MARKER not in report_exports.preview_markdown(meta, plain)


def _rule(kind, start="2026-01-01 00:00:00", end=None, account="a1"):
    return [(account, r, kind, start, end) for r in ("positions", "balances")]


def test_stored_precedence_picks_the_owner_source(tmp_path, household) -> None:
    read = reader(tmp_path, [positions(), balances()], rules=_rule("snaptrade")).read(
        AS_OF
    )
    got = line(networth.compute(household.target, AS_OF, broker=read.broker), BROKERAGE)
    assert (got.value, got.source) == (102500.0, "snaptrade")


def test_rule_not_yet_in_force_is_the_csv_default(tmp_path, household) -> None:
    rules = _rule("snaptrade", start="2026-12-15 00:00:00")
    read = reader(tmp_path, [positions(), balances()], rules=rules).read(AS_OF)
    got = line(networth.compute(household.target, AS_OF, broker=read.broker), BROKERAGE)
    assert got.source == "csv_legacy" and got.excluded_sources == ("snaptrade",)


@pytest.mark.parametrize(
    "rules",
    [None, _rule("snaptrade") + _rule("csv_import", start="2026-06-01 00:00:00")],
    ids=["unreadable", "ambiguous"],
)
def test_unresolved_precedence_blocks_two_families(tmp_path, household, rules) -> None:
    read = reader(tmp_path, [positions(), balances()], rules=rules).read(AS_OF)
    got = line(networth.compute(household.target, AS_OF, broker=read.broker), BROKERAGE)
    assert got.value is None and got.status == networth.BLOCKED
    assert got.blockers == ("source_precedence_unresolved",)


def test_unreadable_precedence_with_one_family_still_values(
    tmp_path, household
) -> None:
    gens = [
        positions(kind="csv_import", valid="2026-11-29 15:00:00", ref="import:7"),
        balances(kind="csv_import", valid="2026-11-29 15:00:05", ref="import:7"),
    ]
    read = reader(tmp_path, gens, rules=None).read(AS_OF)
    got = line(networth.compute(household.target, AS_OF, broker=read.broker), BROKERAGE)
    assert (got.value, got.source) == (102500.0, "csv_import")


def test_pm_reader_bounds_by_the_new_york_market_day(tmp_path) -> None:
    # 02:00 UTC Dec 1 = 21:00 ET Nov 30: inside the Nov 30 read, not excluded
    late = "2026-12-01 02:00:00"
    read = reader(tmp_path, [positions(valid=late), balances(valid=late)]).read(
        date(2026, 11, 30)
    )
    prov = read.provenance
    assert (prov.as_of, prov.excluded_after_as_of) == ("2026-11-30", 0)
    assert read.cache_state != ac.NO_HISTORICAL_SNAPSHOT


def test_reused_batch_ref_across_months_is_not_one_retrieval() -> None:
    facts = av.SourceFacts(
        "csv_import",
        balances_as_of=datetime(2026, 11, 29, 15, tzinfo=timezone.utc),
        balances=(
            av.BalanceFact("cash", "USD", Amount(FieldState.VALUE, Decimal("1"))),
        ),
        holdings_as_of=datetime(2026, 10, 31, 15, tzinfo=timezone.utc),
        holdings=(),
        balances_batch="import:7",
        holdings_batch="import:7",
    )
    assert av.MIXED_AS_OF in av.resolve([facts], AS_OF).blockers


def test_unmapped_and_unregistered_accounts_make_the_total_partial(
    tmp_path, household
) -> None:
    gens = [
        positions(),
        balances(),
        positions("a9", None),
        positions("a8", "Not in register ****0009"),
    ]
    read = reader(tmp_path, gens, Prefer("snaptrade")).read(AS_OF)
    result = networth.compute(
        household.target, AS_OF, broker=read.broker, uncovered=read.uncovered
    )
    assert result.status == "partial"
    assert result.uncovered == {"unmapped": 1, "unregistered": 1}
    cards = networth.kpi_cards(result)
    assert cards[0]["uncovered"] == {"unmapped": 1, "unregistered": 1}
    assert "1 unmapped" in cards[0]["delta"] and "1 unregistered" in cards[0]["delta"]
    assert cards[0]["label"] == "Net worth (partial)"


def _agent_privacy():
    import importlib.util  # noqa: PLC0415

    root = Path(__file__).resolve().parents[5]
    path = root / "deploy/docker/advisor-demo/advisor_demo/privacy.py"
    spec = importlib.util.spec_from_file_location("advisor_demo_privacy_1573", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ai_context_is_pinned_and_passes_the_agent_allowlist_only(tmp_path) -> None:
    agent = _agent_privacy()
    assert agent.CANONICAL_STATES == ac.AI_STATES
    assert agent.CANONICAL_COUNTS == ac.AI_COUNT_KEYS
    read = reader(tmp_path, [positions(), balances(), positions("a9", None)]).read(
        AS_OF
    )
    ctx = ac.ai_context(read)
    assert set(ctx) == ac.AI_CONTEXT_KEYS
    assert set(ctx["account_counts"]) == ac.AI_COUNT_KEYS
    assert all(type(v) is int for v in ctx["account_counts"].values())
    assert agent.status_summary(ctx) == ctx  # exactly what the agent keeps
    leaky = {**ctx, "net_worth": 102500.0, "account": BROKERAGE}
    assert agent.status_summary(leaky) == ctx
    assert not agent.carries_private(ctx)

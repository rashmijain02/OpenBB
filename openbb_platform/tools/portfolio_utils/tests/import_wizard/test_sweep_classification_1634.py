"""Owner-approved sweep classification (#1634).

The #1572 resolver, the advisor reader and the PM canonical reader apply the
owner's classification so ``sweep_unresolved`` clears only for classified
holdings and a sweep is never counted twice; the owner route records it behind
the owner session + CSRF. Synthetic fixtures only: SQLite stand-ins and an
in-memory store. No MySQL, SnapTrade, broker or network access.
"""

# ruff: noqa: S101,D101,D102,D103,S608
# pylint: disable=redefined-outer-name,missing-function-docstring,protected-access

from __future__ import annotations

import ast
import inspect
import sqlite3
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    account_value as av,
    advisor_canonical as ac,
    networth,
    owner_auth,
    sweep_classification_routes as scr,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    sweep_classification as sc,
)
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from . import test_advisor_canonical_1573 as t1573


@pytest.fixture(autouse=True)
def _offline(request, monkeypatch):
    request.getfixturevalue("isolated_network_and_db")
    monkeypatch.delenv(ac.ENABLE_ENV, raising=False)


TS = datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)  # Nov 28 market day
DAY = date(2026, 11, 28)
AT = date(2026, 11, 30)


def amt(value: str) -> Amount:
    return Amount(FieldState.VALUE, D(value))


def hold(iid, value, cash_eq=True, counted="unresolved") -> av.HoldingFact:
    return av.HoldingFact(iid, "USD", amt(value), cash_eq, counted)


def facts(*holdings) -> av.SourceFacts:
    return av.SourceFacts(
        "snaptrade",
        balances_as_of=TS,
        balances=(av.BalanceFact("cash", "USD", amt("2500.00")),),
        holdings_as_of=TS,
        holdings=(hold("VTI", "100000.00", False, "no"), *holdings),
        balances_batch="b1",
        holdings_batch="b1",
    )


def rule(iid="CORE", counted="yes", start=DAY, decided=None) -> av.SweepRule:
    return av.SweepRule(iid, counted, start, decided)


# -- the #1572 resolver ----------------------------------------------------------------
def test_unclassified_sweep_still_blocks() -> None:
    out = av.resolve([facts(hold("CORE", "2500.00"))], AT)
    assert out.total is None and out.blockers == (av.SWEEP_UNRESOLVED,)


def test_in_cash_classification_clears_the_blocker_and_counts_once() -> None:
    out = av.resolve([facts(hold("CORE", "2500.00"))], AT, sweep=[rule()])
    assert out.blockers == ()
    # cash 2,500 + VTI 100,000; the sweep (inside cash) is not added again
    assert out.total == D("102500.00")


def test_separate_classification_counts_the_holding() -> None:
    out = av.resolve([facts(hold("CORE", "300.00"))], AT, sweep=[rule(counted="no")])
    assert out.blockers == () and out.total == D("102800.00")


def test_rule_effective_after_the_holdings_day_does_not_apply() -> None:
    late = rule(start=date(2026, 11, 29))
    out = av.resolve([facts(hold("CORE", "2500.00"))], AT, sweep=[late])
    assert out.blockers == (av.SWEEP_UNRESOLVED,)


def test_withdrawn_classification_blocks_again() -> None:
    rules = [rule(start=date(2026, 11, 27)), rule(counted="unresolved")]
    out = av.resolve([facts(hold("CORE", "2500.00"))], AT, sweep=rules)
    assert out.blockers == (av.SWEEP_UNRESOLVED,)
    # an older withdrawal is superseded by the newer classification
    rules = [
        rule(start=date(2026, 11, 27)),
        rule(counted="unresolved", start=date(2026, 11, 1)),
    ]
    assert av.resolve([facts(hold("CORE", "2500.00"))], AT, sweep=rules).blockers == ()


def test_same_day_rules_pick_the_later_decision_and_refuse_a_tie() -> None:
    early = datetime(2026, 11, 28, 1, 0)
    late = datetime(2026, 11, 28, 2, 0)
    rules = [rule(counted="no", decided=early), rule(counted="yes", decided=late)]
    assert av.sweep_rule_at(rules, "CORE", DAY) == "yes"
    tie = [rule(counted="no", decided=late), rule(counted="yes", decided=late)]
    assert av.sweep_rule_at(tie, "CORE", DAY) is None


def test_only_the_classified_holding_clears() -> None:
    two = facts(hold("CORE", "2500.00"), hold("MMF2", "10.00"))
    out = av.resolve([two], AT, sweep=[rule()])
    assert out.blockers == (av.SWEEP_UNRESOLVED,) and out.total is None


def test_broker_reported_flag_is_never_overridden() -> None:
    reported = facts(hold("CORE", "2500.00", counted="no"))
    out = av.resolve([reported], AT, sweep=[rule(counted="yes")])
    assert out.total == D("105000.00")  # still counted as a holding


def test_rule_value_is_validated() -> None:
    with pytest.raises(ValueError):
        av.SweepRule("CORE", "maybe", DAY)
    with pytest.raises(ValueError):
        av.SweepRule("CORE", "yes", datetime(2026, 11, 28))


def test_networth_passes_the_account_rules_to_the_resolver() -> None:
    """Wiring guard (AST, R8): ``_resolved`` hands ``acct.sweep`` to resolve."""
    tree = ast.parse(inspect.getsource(networth._resolved))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "resolve"
    ]
    (call,) = calls
    (kw,) = [k for k in call.keywords if k.arg == "sweep"]
    assert isinstance(kw.value, ast.Attribute) and kw.value.attr == "sweep"
    assert isinstance(kw.value.value, ast.Name) and kw.value.value.id == "acct"


# -- canonical readers over a SQLite stand-in -----------------------------------------
ACCOUNT = "a1"


def _canonical(tmp_path: Path, rules=(), *, with_tables=True) -> SqlTarget:
    gens = [
        t1573.positions(rows=[t1573.STOCKS, ("CORE", "2500.00", 1, "unresolved")]),
        t1573.balances(),
    ]
    target = t1573.store(tmp_path, gens)
    if with_tables:
        conn = sqlite3.connect(str(tmp_path / "canonical.sqlite"))
        conn.execute(
            "CREATE TABLE instruments (id TEXT, owner_id TEXT, primary_symbol TEXT)"
        )
        for iid in ("VTI", "CORE"):
            conn.execute(
                "INSERT INTO instruments VALUES (?,?,?)", (iid, t1573.OWNER, iid)
            )
        conn.execute(
            "CREATE TABLE sweep_classifications (owner_id TEXT, account_id TEXT, "
            "instrument_id TEXT, counted_in_cash TEXT, effective_from TEXT, "
            "decided_at TEXT)"
        )
        for acct, iid, counted, start in rules:
            conn.execute(
                "INSERT INTO sweep_classifications VALUES (?,?,?,?,?,?)",
                (t1573.OWNER, acct, iid, counted, start, "2026-11-29 10:00:00"),
            )
        conn.commit()
        conn.close()
    return target


def _pm(target) -> pm_canonical.CanonicalPositions:
    return pm_canonical.CanonicalPositions(target, t1573.OWNER, clock=lambda: t1573.NOW)


def _symbols(read) -> dict[str, float | None]:
    return {p.symbol: p.value for p in read.positions}


def test_pm_reader_unclassified_sweep_is_unresolved(tmp_path) -> None:
    got = _pm(_canonical(tmp_path)).read("2026-11-30")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.provenance.cache_state == "partial"


def test_pm_reader_in_cash_classification_clears_and_counts_once(tmp_path) -> None:
    rules = [(ACCOUNT, "CORE", "yes", "2026-11-01")]
    got = _pm(_canonical(tmp_path, rules)).read("2026-11-30")
    cov = got.provenance.coverage[0]
    assert cov["cash"] == "present" and cov["sweep_classified"] == 1
    assert got.provenance.cache_state == "hit"
    # the sweep is inside the cash balance: one CASH row, no CORE holding
    assert _symbols(got) == {"VTI": 100000.0, "CASH": 2500.0}
    assert got.sweep_rules[ACCOUNT][0].instrument_id == "CORE"


def test_pm_reader_separate_classification_keeps_the_holding(tmp_path) -> None:
    rules = [(ACCOUNT, "CORE", "no", "2026-11-01")]
    got = _pm(_canonical(tmp_path, rules)).read("2026-11-30")
    assert got.provenance.coverage[0]["cash"] == "present"
    assert _symbols(got) == {"VTI": 100000.0, "CORE": 2500.0, "CASH": 2500.0}


def test_pm_reader_ignores_rules_of_other_accounts_or_later_days(tmp_path) -> None:
    rules = [
        ("other", "CORE", "yes", "2026-11-01"),
        (ACCOUNT, "CORE", "yes", "2026-11-29"),
    ]
    got = _pm(_canonical(tmp_path, rules)).read("2026-11-30")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert "sweep_classified" not in got.provenance.coverage[0]


@pytest.mark.parametrize(
    "rules",
    [
        [("CORE_A", "yes")],  # only one classified
        [("CORE_A", "yes"), ("CORE_B", "no")],  # classified, but disagreeing
    ],
    ids=["one-classified", "conflicting-values"],
)
def test_pm_reader_shared_symbol_without_one_value_stays_unresolved(
    tmp_path, rules
) -> None:
    """Two unresolved instruments share a symbol; no single value, nothing cleared."""
    gens = [
        t1573.positions(
            rows=[
                t1573.STOCKS,
                ("CORE_A", "1500.00", 1, "unresolved"),
                ("CORE_B", "1000.00", 1, "unresolved"),
            ]
        ),
        t1573.balances(),
    ]
    target = t1573.store(tmp_path, gens)
    conn = sqlite3.connect(str(tmp_path / "canonical.sqlite"))
    conn.execute(
        "CREATE TABLE instruments (id TEXT, owner_id TEXT, primary_symbol TEXT)"
    )
    for iid, sym in (("VTI", "VTI"), ("CORE_A", "CORE"), ("CORE_B", "CORE")):
        conn.execute("INSERT INTO instruments VALUES (?,?,?)", (iid, t1573.OWNER, sym))
    conn.execute(
        "CREATE TABLE sweep_classifications (owner_id TEXT, account_id TEXT, "
        "instrument_id TEXT, counted_in_cash TEXT, effective_from TEXT, "
        "decided_at TEXT)"
    )
    for iid, counted in rules:
        conn.execute(
            "INSERT INTO sweep_classifications VALUES (?,?,?,?,?,?)",
            (t1573.OWNER, ACCOUNT, iid, counted, "2026-11-01", "2026-11-29 10:00:00"),
        )
    conn.commit()
    conn.close()
    got = _pm(target).read("2026-11-30")
    cov = got.provenance.coverage[0]
    assert cov["cash"] == "unresolved"  # sweep_unresolved blocker remains
    assert "sweep_classified" not in cov  # nothing cleared
    assert got.provenance.cache_state == "partial"
    # nothing skipped: both CORE rows keep their value beside the cash balance
    assert _symbols(got) == {
        "VTI": 100000.0,
        "CORE_A": 1500.0,
        "CORE_B": 1000.0,
        "CASH": 2500.0,
    }


def test_pm_reader_without_the_table_fails_closed(tmp_path) -> None:
    got = _pm(_canonical(tmp_path, with_tables=False)).read("2026-11-30")
    assert got.provenance.cache_state == "partial"  # not unavailable
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.sweep_rules == {}


def test_advisor_reader_hands_the_rules_to_the_resolver(tmp_path) -> None:
    rules = [(ACCOUNT, "CORE", "yes", "2026-11-01")]
    source = _pm(_canonical(tmp_path, rules))
    read = ac.AdvisorCanonical(source, t1573.Prefer("snaptrade")).read(AT)
    acct = read.broker[t1573.BROKERAGE]
    assert [r.counted_in_cash for r in acct.sweep] == ["yes"]
    value = av.resolve(acct.facts, AT, "snaptrade", sweep=acct.sweep)
    assert value.blockers == () and value.total == D("102500.00")


def test_advisor_reader_without_rules_keeps_the_blocker(tmp_path) -> None:
    source = _pm(_canonical(tmp_path))
    read = ac.AdvisorCanonical(source, t1573.Prefer("snaptrade")).read(AT)
    acct = read.broker[t1573.BROKERAGE]
    value = av.resolve(acct.facts, AT, "snaptrade", sweep=acct.sweep)
    assert value.blockers == (av.SWEEP_UNRESOLVED,)


# -- the writer (SQL-text level, no MySQL) ----------------------------------------------
OWNER_ID = "00000000-0000-4000-8000-00000000000a"
ACCT_ID = str(uuid.UUID(int=0xA11CE))
INST_ID = str(uuid.UUID(int=0xC0DE))


class Cur:
    def __init__(self, db, lifecycle="active", instrument=True) -> None:
        self.db, self.lifecycle, self.instrument = db, lifecycle, instrument
        self.sql: list[str] = []
        self.last = ""

    def execute(self, sql, params=()):  # noqa: ARG002
        self.sql.append(sql)
        self.last = sql

    def fetchone(self):
        if "DATABASE()" in self.last:
            return (self.db,)
        if "FROM accounts" in self.last:
            return None if self.lifecycle is None else (self.lifecycle,)
        if "FROM instruments" in self.last:
            return ("x",) if self.instrument else None
        return None

    def close(self):
        pass


class Conn:
    def __init__(self, cur) -> None:
        self.cur, self.commits, self.rollbacks = cur, 0, 0

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _req(**kw) -> sc.ClassificationRequest:
    base = {
        "owner_id": OWNER_ID,
        "account_id": ACCT_ID,
        "instrument_id": INST_ID,
        "counted_in_cash": "yes",
        "effective_from": DAY,
    }
    return sc.ClassificationRequest(**{**base, **kw})


def test_writer_dry_run_writes_nothing() -> None:
    conn = Conn(Cur("openbb_portfolio"))
    out = sc.record_classification(conn, _req())
    assert not out.applied and conn.commits == 0
    assert not any("INSERT" in s for s in conn.cur.sql)


def test_writer_apply_inserts_exactly_the_granted_columns() -> None:
    from portfolio_utils.portfolio_db import migrate_sweep_classification as m

    conn = Conn(Cur("openbb_portfolio"))
    out = sc.record_classification(conn, _req(), apply=True)
    assert out.applied and conn.commits == 1 and len(out.decision_sha256) == 64
    (insert,) = [s for s in conn.cur.sql if s.startswith("INSERT")]
    cols = insert.split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
    assert tuple(cols) == m.INSERT_COLUMNS


@pytest.mark.parametrize(
    ("cur", "code"),
    [
        (Cur("openbb_fmp_cache_test"), "database_mismatch"),
        (Cur("openbb_portfolio", lifecycle=None), "account_not_found"),
        (Cur("openbb_portfolio", lifecycle="excluded"), "account_excluded"),
        (Cur("openbb_portfolio", instrument=False), "instrument_not_found"),
    ],
)
def test_writer_refusals_write_nothing(cur, code) -> None:
    conn = Conn(cur)
    with pytest.raises(sc.ClassificationRefused) as info:
        sc.record_classification(conn, _req(), apply=True)
    assert info.value.code == code
    assert conn.commits == 0 and not any("INSERT" in s for s in cur.sql)


def test_writer_refuses_the_live_fmp_database_by_name() -> None:
    conn = Conn(Cur("openbb_fmp_cache_test"))
    with pytest.raises(sc.ClassificationRefused) as info:
        sc.record_classification(
            conn, _req(), apply=True, database="openbb_fmp_cache_test"
        )
    assert info.value.code == "database_refused" and conn.cur.sql == []


@pytest.mark.parametrize(
    "bad",
    [{"account_id": "1; DROP"}, {"counted_in_cash": "maybe"}, {"owner_id": ""}],
)
def test_writer_validates_before_any_sql(bad) -> None:
    conn = Conn(Cur("openbb_portfolio"))
    with pytest.raises(sc.ClassificationRefused):
        sc.record_classification(conn, _req(**bad), apply=True)
    assert conn.cur.sql == []


# -- the owner route -------------------------------------------------------------------
TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-0123456789"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BODY = {
    "account_id": ACCT_ID,
    "instrument_id": INST_ID,
    "counted_in_cash": "yes",
    "effective_from": "2026-11-28",
}


class Store:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.refuse: str | None = None

    def record(self, req, *, apply):
        if self.refuse:
            raise sc.ClassificationRefused(self.refuse)
        self.calls.append((req, apply))
        return sc.ClassificationResult("r" * 8, "a" * 64, apply)


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER_ID)
    monkeypatch.delenv(f"{sc.ENV_PREFIX}USER", raising=False)
    ev = EvidenceStore(tmp_path / "ev")
    ev.ensure()
    wizard = Wizard(ev, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    control = cc.ConnectorControl(cc.InMemoryControlRepository(), cc.InMemoryJobQueue())
    store = Store()
    app = create_app(wizard, control=control, sweeps=store)
    return TestClient(app), store


def _login(c: TestClient) -> dict[str, str]:
    res = c.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    assert res.status_code == 200, res.text
    cookie = res.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    c.cookies.clear()
    return {
        **AUTH,
        "Cookie": f"{owner_auth.COOKIE_NAME}={cookie}",
        owner_auth.CSRF_HEADER: res.json()["csrf_token"],
    }


def test_route_needs_token_owner_session_and_csrf(client) -> None:
    c, store = client
    assert c.post(scr.PATH, json=BODY).status_code in (401, 403)
    assert c.post(scr.PATH, json=BODY, headers=AUTH).status_code == 403
    headers = _login(c)
    no_csrf = {k: v for k, v in headers.items() if k != owner_auth.CSRF_HEADER}
    assert c.post(scr.PATH, json=BODY, headers=no_csrf).status_code == 403
    assert store.calls == []
    res = c.post(scr.PATH, json=BODY, headers=headers)
    assert res.status_code == 200, res.text
    ((req, apply),) = store.calls
    assert apply is True and req.owner_id == OWNER_ID  # the session's owner
    assert req.effective_from == DAY and req.counted_in_cash == "yes"
    assert res.json()["applied"] is True


def test_route_owner_comes_from_the_session_not_the_body(client) -> None:
    c, store = client
    other = str(uuid.UUID(int=0xBAD))
    res = c.post(scr.PATH, json={**BODY, "owner_id": other}, headers=_login(c))
    assert res.status_code == 200
    assert store.calls[0][0].owner_id == OWNER_ID


def test_route_dry_run_and_validation(client) -> None:
    c, store = client
    headers = _login(c)
    assert (
        c.post(scr.PATH, json={**BODY, "dry_run": True}, headers=headers).json()[
            "applied"
        ]
        is False
    )
    assert store.calls[-1][1] is False
    for bad in (
        {**BODY, "effective_from": "28/11/2026"},
        {**BODY, "counted_in_cash": "maybe"},
        {**BODY, "account_id": 7},
        {**BODY, "dry_run": "yes"},
    ):
        assert c.post(scr.PATH, json=bad, headers=headers).status_code == 422


def test_route_refusal_is_409_and_unconfigured_is_503(client, tmp_path) -> None:
    c, store = client
    headers = _login(c)
    store.refuse = "account_excluded"
    res = c.post(scr.PATH, json=BODY, headers=headers)
    assert res.status_code == 409 and "account_excluded" in res.text
    assert scr.default_store() is None  # no PDP_PORTFOLIO_DB_USER: route is a 503

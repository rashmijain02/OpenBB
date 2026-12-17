"""Legacy-import generations the CSV register already values (#1624, item 5).

From the #1573 review (LOW): with the canonical flag on, an account whose
``legacy_unverified`` generation comes from the legacy import counted as
unverified, so net worth read ``partial`` even when the register values that
account from the same CSV. It now counts only where the register line has no
value: a partial read never looks complete. Synthetic fixtures only.
"""

# ruff: noqa: D103,F811
# pylint: disable=redefined-outer-name,missing-function-docstring,unused-import

from __future__ import annotations

import json
from datetime import date

from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    advisor_canonical as ac,
    networth,
)
from portfolio_utils.import_wizard.app import create_app

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from .test_advisor_canonical_1573 import (  # noqa: F401  (fixtures and helpers)
    Prefer,
    _offline,
    balances,
    line,
    positions,
    reader,
)
from .test_networth_1496 import (  # noqa: F401  (pytest fixtures)
    AS_OF,
    AUTH,
    BROKERAGE,
    household,
    wizard,
)

ELSEWHERE = "Old brokerage ****0009"  # approved label, not in the register


def legacy(account="a1", label=BROKERAGE):
    return positions(
        account,
        label,
        kind="csv_legacy",
        completeness="legacy_unverified",
        ref="legacy:1",
    )


def test_register_valued_legacy_generation_is_not_a_gap(tmp_path, household) -> None:
    read = reader(tmp_path, [legacy()]).read(AS_OF)
    assert read.register_backed == {BROKERAGE: 1} and read.unverified == 0
    plain = networth.compute(household.target, AS_OF)
    result = networth.compute(
        household.target,
        AS_OF,
        broker=read.broker,
        uncovered=read.uncovered,
        register_backed=read.register_backed,
    )
    assert line(result, BROKERAGE).value is not None  # the register values it
    assert "unverified" not in result.uncovered
    assert result.status == plain.status


def test_legacy_generation_the_register_does_not_value_stays_partial(
    tmp_path, household
) -> None:
    read = reader(tmp_path, [legacy("a9", ELSEWHERE)]).read(AS_OF)
    assert read.register_backed == {ELSEWHERE: 1}
    result = networth.compute(
        household.target,
        AS_OF,
        broker=read.broker,
        uncovered=read.uncovered,
        register_backed=read.register_backed,
    )
    assert result.uncovered == {"unverified": 1}
    assert result.status == "partial"  # never a complete-looking total


def test_partial_completeness_still_counts_as_unverified(tmp_path) -> None:
    gen = positions(kind="csv_legacy", completeness="partial")
    read = reader(tmp_path, [gen, balances()]).read(AS_OF)
    assert read.register_backed == {} and read.unverified == 1


def test_snaptrade_legacy_unverified_is_not_register_backed(tmp_path) -> None:
    gen = positions(completeness="legacy_unverified")  # kind snaptrade
    read = reader(tmp_path, [gen, balances()]).read(AS_OF)
    assert read.register_backed == {} and read.unverified == 1


def test_ai_context_still_counts_legacy_generations_as_unverified(tmp_path) -> None:
    read = reader(tmp_path, [legacy()]).read(AS_OF)
    ctx = ac.ai_context(read)
    assert ctx["account_counts"]["unverified_generations"] == 1
    assert BROKERAGE not in json.dumps(ctx)
    assert read.lineage()["register_backed_generations"] == 1


def test_routes_pass_register_backed_to_net_worth(
    tmp_path, household, monkeypatch
) -> None:
    adv = reader(tmp_path, [legacy()], Prefer("csv_legacy"))
    monkeypatch.setenv(ac.ENABLE_ENV, "1")
    monkeypatch.setattr(ac, "from_env", lambda env=None: adv)
    client = TestClient(create_app(household))
    params = {"as_of": AS_OF.isoformat()}
    cards = client.get("/advisor/networth/kpis", params=params, headers=AUTH).json()
    assert "uncovered" not in cards[0]
    fig = client.get("/advisor/networth/history", params=params, headers=AUTH).json()
    assert fig["provenance"]["register_backed_generations"] == 1
    text = client.get("/advisor/accounts/coverage", params=params, headers=AUTH).text
    assert "1 legacy-import generation(s) not valued here" in text


def test_register_line_without_a_value_keeps_the_gap(tmp_path, household) -> None:
    early = date(2026, 10, 15)  # before the register's first CSV snapshot
    read = reader(tmp_path, [legacy()]).read(early)
    result = networth.compute(
        household.target,
        early,
        broker=read.broker,
        uncovered=read.uncovered,
        register_backed=read.register_backed,
    )
    assert line(result, BROKERAGE).value is None
    assert result.uncovered.get("unverified") == 1


def test_without_register_backed_legacy_stays_unverified(tmp_path, household) -> None:
    # a caller that does not pass register_backed fails closed (#1573 behaviour)
    read = reader(tmp_path, [legacy()]).read(AS_OF)
    assert read.uncovered == {"unverified": 1}
    result = networth.compute(
        household.target, AS_OF, broker=read.broker, uncovered=read.uncovered
    )
    assert result.uncovered == {"unverified": 1} and result.status == "partial"


def test_relief_never_hides_other_unverified_generations(tmp_path, household) -> None:
    gens = [legacy(), positions("a9", ELSEWHERE, completeness="partial")]
    read = reader(tmp_path, gens).read(AS_OF)
    result = networth.compute(
        household.target,
        AS_OF,
        broker=read.broker,
        uncovered=read.uncovered,
        register_backed=read.register_backed,
    )
    assert result.uncovered == {"unverified": 1} and result.status == "partial"

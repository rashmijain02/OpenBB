"""#1534: IBKR mirror and Nautilus handoff are honest placeholders.

No fabricated broker or readiness state: no rows, no numbers, status
``unavailable`` with a reason, titles that never say "Live" or "MOCK".
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advisor_demo import registry  # noqa: E402
from advisor_demo.app import app  # noqa: E402
from advisor_demo.widgets import REGISTRY  # noqa: E402

IBKR = ("pm_tr_ibkr_kpis", "pm_tr_ibkr_pos", "pm_tr_ibkr_orders", "pm_tr_ibkr_exec")
IBKR_REASON = "IBKR not connected (see #1517)"
NAUTILUS_REASON = "awaiting #1355 (HFP Nautilus runtime)"
ALL = {**{w: IBKR_REASON for w in IBKR}, "bt_nautilus": NAUTILUS_REASON}
FABRICATED = re.compile(
    r"ready|draft|submitted|net liq|\$|USD|JPM|XOM|MSFT|NVDA|BUY|SELL|STP",
    re.IGNORECASE,
)


TOKEN = "test-advisor-token"  # noqa: S105  # nosec B105 - test value


@pytest.fixture(scope="module")
def client():
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("ADVISOR_DEMO_TOKEN_FILE", raising=False)
        mp.setenv("ADVISOR_DEMO_TOKEN", TOKEN)
        mp.setenv("ADVISOR_DEMO_QUERY_PER_MINUTE", "10000")
        yield TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


def _strip_reason(text: str, reason: str) -> str:
    return text.replace(reason, "")


@pytest.mark.parametrize("wid", sorted(ALL))
@pytest.mark.parametrize("hide", ["show", "hide"])
def test_placeholder_has_no_data_and_says_unavailable(client, wid, hide):
    reason = ALL[wid]
    body = client.get(f"/w/{wid}", params={"hide_amounts": hide}).json()
    wtype = REGISTRY[wid].type
    if wtype == "table":
        assert isinstance(body, list) and len(body) == 1, wid
        (row,) = body
        assert set(row) == {"state", "reason"}, wid
        assert row["state"] == "unavailable" and row["reason"] == reason, wid
        leftover = ""
    elif wtype == "metric":
        assert len(body) == 1, wid
        (card,) = body
        assert card["value"] == "unavailable", wid
        assert card["delta"] == reason, wid
        assert not isinstance(card["value"], (int, float)), wid
        leftover = _strip_reason(str(card.get("label", "")), reason)
    else:
        assert wtype == "markdown", wid
        assert isinstance(body, str) and "unavailable" in body, wid
        assert reason in body, wid
        assert "|" not in body, "no table rows"
        leftover = _strip_reason(body, reason)
    # No digits anywhere outside the reason's own issue numbers, no claims.
    assert not re.search(r"\d", leftover), (wid, leftover)
    assert not FABRICATED.search(leftover), (wid, leftover)


def test_ibkr_tables_declare_only_status_columns():
    for wid in ("pm_tr_ibkr_pos", "pm_tr_ibkr_orders", "pm_tr_ibkr_exec"):
        cols = REGISTRY[wid].extra["data"]["table"]["columnsDefs"]
        assert {c["field"] for c in cols} == {"state", "reason"}, wid


@pytest.mark.parametrize("wid", sorted(ALL))
def test_titles_are_honest_and_not_mock_or_live(client, wid):
    name = REGISTRY[wid].manifest()["name"]
    assert not name.startswith("MOCK"), wid
    assert "live" not in name.lower(), wid
    if wid in IBKR:
        assert name.startswith("IBKR mirror (not connected)"), wid
    else:
        assert "awaiting #1355" in name, wid
    assert wid in registry.NOT_CONNECTED
    desc = REGISTRY[wid].description
    assert "live" not in desc.lower() or "not live" in desc.lower(), wid
    assert REGISTRY[wid].manifest()["endpoint"] == f"w/{wid}"


def test_ibkr_widgets_stay_read_only(client):
    for wid in IBKR:
        manifest = REGISTRY[wid].manifest()
        assert "read-only" in manifest["description"].lower(), wid
        assert client.post(f"/w/{wid}").status_code in (404, 405), wid

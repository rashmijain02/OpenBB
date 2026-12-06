"""Paper position sizer and paper order batches (#1510, AC-19).

Synthetic only: an in-memory paper book, explicit plan inputs and a temp-dir
SQLite story store. Nothing opens the live paper engine, MySQL or a broker.
"""

# pylint: disable=redefined-outer-name,protected-access
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# The sizer runs the fmp_trading gates, which the image installs beside this
# extension (deploy/docker/Dockerfile). This package's own test environment
# may not, so fall back to the checkout's copy.
if importlib.util.find_spec("openbb_fmp_trading") is None:
    sys.path.append(str(Path(__file__).resolve().parents[3] / "fmp_trading"))

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from openbb_mcp_server.story_adapters import paper as story_paper
from openbb_portfolio_intel.widget_backend import _shared, paper_sizer
from openbb_portfolio_intel.widget_backend.main import app

TOKEN = "sizer-test-token"  # noqa: S105  # nosec B105 - synthetic test token
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = ("/tt/sizer", "/tt/batches")
# 10:00 ET on a weekday: G1 (flat by close) passes.
MORNING = datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)
EMPTY_BOOK = paper_sizer.Book(cash=Decimal("100000"))


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """Token configured; synthetic book; empty batch store path."""
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(paper_sizer, "paper_book", lambda: (EMPTY_BOOK, ""))
    monkeypatch.setattr(
        paper_sizer, "batch_store_path", lambda: tmp_path / "story_runs.sqlite"
    )
    monkeypatch.delenv(paper_sizer.RISK_PCT_ENV, raising=False)
    return TestClient(app)


def _size(entry: str, stop: str, book=EMPTY_BOOK) -> paper_sizer.Sizing:
    return paper_sizer.size_plan(
        "ACME",
        risk_pct=Decimal("1"),
        equity=Decimal("100000"),
        equity_source="explicit",
        entry=Decimal(entry),
        stop=Decimal(stop),
        plan_source="explicit",
        book=book,
        now=MORNING,
    )


# --- Acceptance: 100k at 1% with a $2 stop -> 500 shares, G6 shown ----------


def test_g6_rejected_plan_is_listed_flagged_and_never_submittable():
    sizing = _size("50", "48")  # $2 stop
    assert sizing.shares == 500
    assert sizing.notional == Decimal("25000")
    assert sizing.cap_notional == Decimal("10000")  # G6: 10% of equity
    assert sizing.cap_shares == 200
    assert sizing.binding == "G6 cap"
    g6 = {g.code: g for g in sizing.gates}["G6"]
    assert g6.status == "REJECT" and "max_position_size" in g6.reason
    assert not sizing.submittable

    text = paper_sizer.render_sizing(sizing)
    assert "500 shares" in text and "G6 cap" in text
    assert "| G6 | max_position_size | ❌ REJECT |" in text
    assert "can never be submitted" in text

    with pytest.raises(paper_sizer.NotSubmittable, match="G6"):
        paper_sizer.batch_arguments(sizing, "plan-1")
    # Even if forced into the existing gated prepare, the batch is refused.
    forced = {
        "plan_id": "plan-1",
        "tickets": [{"symbol": "ACME", "action": "Buy", "quantity": "500"}],
        "verdict_gate_pass": False,
        "verdict_gates": [
            {
                "name": g.code,
                "threshold": g.gate,
                "actual": g.status,
                "passed": g.status == "pass",
            }
            for g in sizing.gates
        ],
    }
    with pytest.raises(ValueError, match="cannot be submitted"):
        story_paper.normalize("submit_batch", forced)


def test_plan_inside_the_cap_passes_and_builds_a_gated_batch():
    sizing = _size("10", "8")  # 500 shares x $10 = 5,000 <= 10,000
    assert sizing.binding == "risk %"
    assert sizing.submittable
    args = paper_sizer.batch_arguments(sizing, "plan-2")
    assert args["tickets"][0]["quantity"] == "500"
    assert all(g["passed"] for g in args["verdict_gates"])
    # The existing prepare validator accepts it (approval still needed there).
    assert story_paper.normalize("submit_batch", args)["verdict_gate_pass"]


def test_unknown_book_makes_position_gates_unknown_not_pass():
    sizing = _size("10", "8", book=None)
    by_code = {g.code: g.status for g in sizing.gates}
    assert by_code["G2"] == by_code["G7"] == by_code["G8"] == "unknown"
    assert by_code["G3"] == by_code["G4"] == "session"
    assert not sizing.submittable


def test_duplicate_position_in_the_book_rejects_g8():
    book = paper_sizer.Book(
        cash=Decimal("90000"), positions={"ACME": (Decimal("10"), Decimal("9"))}
    )
    sizing = _size("10", "8", book=book)
    assert {g.code: g.status for g in sizing.gates}["G8"] == "REJECT"


def test_unknown_equity_or_plan_is_unknown_not_zero():
    sizing = paper_sizer.size_plan(
        "ACME",
        risk_pct=Decimal("1"),
        equity=None,
        equity_source="no account",
        entry=Decimal("10"),
        stop=Decimal("8"),
        plan_source="explicit",
    )
    assert sizing.shares is None and "unknown" in sizing.reason
    assert "Size: unknown" in paper_sizer.render_sizing(sizing)


# --- Routes ------------------------------------------------------------------


def test_sizer_route_renders_g6_flag_and_needs_209_note(wired, monkeypatch):
    resp = wired.get(
        "/tt/sizer",
        params={"symbol": "ACME", "risk_pct": "1", "entry": "50", "stop": "48"},
        headers=AUTH,
    )
    assert resp.status_code == 200
    assert "500 shares" in resp.text and "REJECT" in resp.text
    assert "PAPER ONLY" in resp.text

    monkeypatch.setattr(
        paper_sizer,
        "persisted_plan",
        lambda sym: (
            None,
            None,
            f"no persisted plan for {sym}. {paper_sizer.NEEDS_209}",
        ),
    )
    resp = wired.get("/tt/sizer", params={"symbol": "ACME"}, headers=AUTH)
    assert resp.status_code == 200
    assert "#209" in resp.text and "Size: unknown" in resp.text
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_default_risk_pct_is_owner_input_else_risk_config(monkeypatch):
    monkeypatch.delenv(paper_sizer.RISK_PCT_ENV, raising=False)
    assert paper_sizer.default_risk_pct() == Decimal("1")
    monkeypatch.setenv(paper_sizer.RISK_PCT_ENV, "0.5")
    assert paper_sizer.default_risk_pct() == Decimal("0.5")
    monkeypatch.setenv(paper_sizer.RISK_PCT_ENV, "50")  # out of range: ignored
    assert paper_sizer.default_risk_pct() == Decimal("1")


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_403_without_or_with_a_wrong_token(wired, route):
    assert wired.get(route).status_code == 403
    assert wired.get(route, headers={"Authorization": "Bearer nope"}).status_code == 403
    assert wired.get(route, headers=AUTH).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_blocked_without_a_server_token(monkeypatch, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")

    def boom():
        raise AssertionError("no source may be read when blocked")

    monkeypatch.setattr(paper_sizer, "paper_book", boom)
    monkeypatch.setattr(paper_sizer, "batch_store_path", boom)
    resp = TestClient(app).get(route, headers=AUTH)
    assert resp.status_code == 200
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_sizer_is_unavailable_without_the_gates(wired, monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a: None if name == "openbb_fmp_trading" else real(name, *a),
    )
    resp = wired.get("/tt/sizer", params={"symbol": "ACME"}, headers=AUTH)
    assert resp.status_code == 200 and "not installed" in resp.text
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_there_is_no_submit_route():
    """Paper only and read only: no non-GET route under /tt/sizer or /tt/batches."""
    for route in app.routes:
        path = getattr(route, "path", "")
        if path.startswith(("/tt/sizer", "/tt/batches")):
            assert set(getattr(route, "methods", set())) <= {"GET", "HEAD"}, path


# --- Batches -----------------------------------------------------------------


def _store(path: Path) -> None:
    """A synthetic story store, with the real schema the PaperStore creates."""
    store = story_paper.PaperStore(path, path.parent / "paper")
    now = datetime.now(timezone.utc)
    ok_gates = [
        {"name": f"G{n}", "threshold": "t", "actual": "pass", "passed": True}
        for n in (1, 2, 5, 6, 7, 8)
    ]
    rows = [
        ("a" * 32, "pending", now + timedelta(minutes=10), ok_gates, True, 2),
        ("b" * 32, "applied", now - timedelta(hours=1), ok_gates, True, 3),
        ("c" * 32, "pending", now - timedelta(minutes=1), ok_gates, True, 1),
    ]
    with store.connect() as conn:
        for i, (rid, status, expires, gates, verdict, n) in enumerate(rows):
            args = {
                "plan_id": f"plan-{i}",
                "tickets": [{"symbol": "ACME", "action": "Buy", "quantity": "1"}] * n,
                "verdict_gate_pass": verdict,
                "verdict_gates": gates,
            }
            conn.execute(
                "INSERT INTO story_paper_requests (request_id, principal,"
                " sandbox_id, run_id, action, arguments, argument_sha256,"
                " manifest_version, expires_at, nonce, operation_id, status,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    "p",
                    "s" * 32,
                    "r",
                    "submit_batch",
                    json.dumps(args),
                    "x",
                    "1",
                    expires.isoformat(),
                    "n" * 32,
                    f"op-{i}",
                    status,
                    (now + timedelta(seconds=i)).isoformat(),
                ),
            )
        conn.execute(
            "INSERT INTO story_paper_requests (request_id, principal, sandbox_id,"
            " run_id, action, arguments, argument_sha256, manifest_version,"
            " expires_at, nonce, operation_id, status, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "d" * 32,
                "p",
                "s" * 32,
                "r",
                "record_fill",
                "{}",
                "x",
                "1",
                now.isoformat(),
                "n" * 32,
                "op-fill",
                "applied",
                now.isoformat(),
            ),
        )


def test_batches_render_gate_results_and_approval_state(wired, tmp_path):
    _store(tmp_path / "story_runs.sqlite")
    resp = wired.get("/tt/batches", headers=AUTH)
    assert resp.status_code == 200
    rows = {r["plan"]: r for r in resp.json()}
    assert set(rows) == {"plan-0", "plan-1", "plan-2"}  # fills are not batches
    assert rows["plan-0"]["approval"] == "awaiting approval"
    assert rows["plan-0"]["orders"] == 2
    assert rows["plan-1"]["state"] == "✅ applied to paper"
    assert rows["plan-2"]["approval"] == "expired"
    assert rows["plan-0"]["gates"].startswith("✅ 6 passed")
    assert resp.headers["x-pi-data-state"] == "live"


def test_missing_batch_store_is_unavailable_not_empty(wired):
    resp = wired.get("/tt/batches", headers=AUTH)
    assert resp.status_code == 200
    (row,) = resp.json()
    assert row["state"] == "unavailable" and row["orders"] is None
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_batch_store_is_opened_read_only(tmp_path):
    path = tmp_path / "story_runs.sqlite"
    _store(path)
    before = path.read_bytes()
    paper_sizer.batch_rows(path)
    assert path.read_bytes() == before
    with pytest.raises(sqlite3.OperationalError):
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        conn.execute("DELETE FROM story_paper_requests")

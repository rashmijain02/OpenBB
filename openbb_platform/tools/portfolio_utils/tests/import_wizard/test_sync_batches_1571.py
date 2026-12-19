"""'API sync batches' review in Documents & Review (FS-030 #1571).

Synthetic values only. The staged batches are in-memory publisher candidates;
the decision store is the real owner-decision writer over an in-memory DB
fake. No SnapTrade, broker or database access.
"""

# ruff: noqa: D101, D102, D103, S101

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard import (
    owner_auth,
    sync_batches as sb,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.portfolio_db import connector_control as cc
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    owner_decisions as od,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.reconciliation.types import Decision
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ..portfolio_db.owner_decision_fakes import FakeOwnerConn

TOKEN = "synthetic-widget-token"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-0123456789"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
ACCOUNT = "acct-canon-0001"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
T0 = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)
# Canaries: must never appear in any response or log line.
MARKET_VALUE = "8675309.17"
UNITS = "4242.5"
CASH = "31337.42"
FULL_NUMBER = "Z99887766"
DESCRIPTION = "canary-dividend-text"


def val(x: str) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


ABSENT = Amount(FieldState.ABSENT)


def snapshot(**kw) -> sp.SnapshotCandidate:
    base = dict(
        owner_id=OWNER,
        account_id=ACCOUNT,
        resource="positions",
        source_kind="snaptrade",
        valid_as_of=T0,
        observed_at=T0.replace(hour=22),
        completeness="complete",
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:0001",
        policy_epoch=1,
        positions=(
            sp.PositionRow(
                instrument_id="ins-0001",
                position_discriminator="",
                currency="USD",
                units=val(UNITS),
                price=ABSENT,
                market_value=val(MARKET_VALUE),
                cost_basis_total=ABSENT,
                cost_basis_per_unit=ABSENT,
            ),
        ),
    )
    base.update(kw)
    return sp.SnapshotCandidate(**base)


def act_row(name: str, **kw) -> ap.ActivityRevisionRow:
    base = dict(
        lineage_key=f"snaptrade:bind1:{ACCOUNT}:{name}",
        activity_class="dividend",
        trade_date=date(2026, 12, 15),
        original_type="DIV",
        currency="USD",
        valid_as_of=T0,
        amount=val(CASH),
        description=DESCRIPTION,
    )
    base.update(kw)
    return ap.ActivityRevisionRow(**base)


def activities(rows=None, **kw) -> ap.ActivityCandidate:
    rows = (
        (
            act_row("tx-1"),
            act_row("tx-2", supersedes_content_sha256="9" * 64),
            act_row("tx-3", lifecycle=ap.LIFECYCLE_CANCELLED),
        )
        if rows is None
        else tuple(rows)
    )
    base = dict(
        owner_id=OWNER,
        account_id=ACCOUNT,
        source_kind="snaptrade",
        valid_as_of=T0,
        observed_at=T0.replace(hour=22),
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:0002",
        policy_epoch=1,
        rows=rows,
    )
    base.update(kw)
    return ap.ActivityCandidate(**base)


def decision(klass: str, outcome: str = "needs_review") -> Decision:
    return Decision(
        decision_id=str(uuid.uuid4()),
        candidate_ref="x",
        resource="activities",
        account_id=ACCOUNT,
        outcome=outcome,
        discrepancy_class=klass,
        reasons=(),
        evidence_refs=(),
        decided_by="auto_policy",
        precedence_rule_id=None,
    )


class Source:
    def __init__(self, batches) -> None:
        self.batches = list(batches)
        self.calls = 0

    def staged_batches(self, owner_id: str):
        self.calls += 1
        return [b for b in self.batches if b.candidate.owner_id == owner_id]


class Harness:
    def __init__(self, client, source, conn) -> None:
        self.client = client
        self.source = source
        self.conn = conn

    def login(self) -> dict[str, str]:
        res = self.client.post(
            "/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH
        )
        assert res.status_code == 200, res.text
        cookie = res.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        self.client.cookies.clear()
        return {
            **AUTH,
            "Cookie": f"{owner_auth.COOKIE_NAME}={cookie}",
            owner_auth.CSRF_HEADER: res.json()["csrf_token"],
        }

    def rows(self) -> list[dict]:
        res = self.client.get(sb.LIST_PATH, headers=AUTH)
        assert res.status_code == 200, res.text
        return res.json()

    def row(self, kind: str) -> dict:
        return next(r for r in self.rows() if r["resource"] == kind)

    def decide(self, headers, batch_id, body):
        return self.client.post(
            sb.DECISION_PATH.format(batch_id=batch_id), json=body, headers=headers
        )


def staged(candidate, **kw) -> sb.StagedBatch:
    base = dict(
        candidate=candidate,
        account_label=f"Fidelity Individual {FULL_NUMBER}",
        duplicates=2,
        quarantined=1,
    )
    base.update(kw)
    return sb.StagedBatch(**base)


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> Harness:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wizard = Wizard(store, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    control = cc.ConnectorControl(cc.InMemoryControlRepository(), cc.InMemoryJobQueue())
    conn = FakeOwnerConn()
    conn.epochs[OWNER] = [1]
    source = Source(
        [
            staged(snapshot()),
            staged(
                activities(),
                decisions=(
                    decision("source_only"),
                    decision("ambiguous_match"),
                    decision("none", "accepted"),
                ),
            ),
        ]
    )
    sources = sb.ReviewSources(
        batches=source,
        decisions=od.MySqlOwnerDecisionStore(connect=lambda: conn),
    )
    app = create_app(wizard, control=control, review=sources, clock=lambda: NOW)
    return Harness(TestClient(app), source, conn)


def _assert_no_canaries(text: str) -> None:
    for canary in (MARKET_VALUE, UNITS, CASH, FULL_NUMBER, DESCRIPTION, "ins-0001"):
        assert canary not in text, canary
    assert OWNER_SECRET not in text


# -- widget and listing -------------------------------------------------------


def test_manifest_declares_the_widget_with_ai_retrieval_off() -> None:
    spec = widgets_manifest()[sb.WIDGET_ID]
    assert sb.WIDGET_ID.startswith(ai_privacy.PRIVATE_WIDGET_PREFIXES)
    assert spec["disableRetrievalForCopilot"] is True
    assert spec["type"] == "table"
    assert spec["category"] == "Documents & Review"
    assert "/" + spec["endpoint"] == sb.LIST_PATH
    # not an upload: no upload picker, no upload form
    assert not [p for p in spec.get("params", []) if p.get("paramName") == "upload_id"]
    fields = {c["field"] for c in spec["data"]["table"]["columnsDefs"]}
    for name in (
        "source_type",
        "account",
        "scope",
        "data_as_of",
        "retrieved_at",
        "coverage",
        "rows",
        "duplicates",
        "corrections",
        "unmatched",
        "quarantined",
        "discrepancies",
        "candidate_sha256",
        "review_state",
    ):
        assert name in fields, name


def test_batches_list_scope_dates_counts_and_classes(h: Harness) -> None:
    rows = h.rows()
    assert len(rows) == 2
    act = h.row("activities")
    assert act["source_type"] == sb.SOURCE_TYPE
    assert "not an uploaded file" in act["source_type"]
    assert act["source"] == sb.SOURCE_LABEL
    assert act["data_as_of"] == "2026-12-16"
    assert act["retrieved_at"] == "2026-12-16T22:00:00Z"
    assert act["rows"] == 3
    assert act["corrections"] == 1
    assert act["cancellations"] == 1
    assert act["duplicates"] == 2
    assert act["quarantined"] == 1
    assert act["unmatched"] == 2  # source_only + ambiguous_match
    assert act["discrepancies"] == "ambiguous_match: 1; none: 1; source_only: 1"
    assert act["candidate_sha256"] == activities().candidate_sha256
    assert act["review_state"] == "awaiting owner review"
    snap = h.row("positions")
    assert snap["coverage"] == "complete"
    assert snap["corrections"] == 0
    assert snap["discrepancies"] == "none recorded"


def test_rows_are_masked_and_stamped_private(h: Harness) -> None:
    res = h.client.get(sb.LIST_PATH, headers=AUTH)
    _assert_no_canaries(res.text)
    rows = res.json()
    assert all(
        r[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL for r in rows
    )
    assert rows[0]["account"].endswith("****9877") or "****" in rows[0]["account"]
    assert FULL_NUMBER not in rows[0]["account"]


def test_batch_ids_are_opaque_and_stable(h: Harness) -> None:
    first = [r["batch_id"] for r in h.rows()]
    assert first == [r["batch_id"] for r in h.rows()]
    assert all(sb.BATCH_ID.fullmatch(b) for b in first)
    assert ACCOUNT not in " ".join(first)


def test_listing_without_a_stager_is_an_empty_state(h: Harness) -> None:
    """#1693: no stager configured is not an error tile; it lists nothing."""
    h.client.app.state.review = sb.ReviewSources(batches=None, decisions=None)
    res = h.client.get(sb.LIST_PATH, headers=AUTH)
    assert res.status_code == 200
    assert res.json() == []


def test_listing_stager_error_stays_an_error(h: Harness) -> None:
    class Boom:
        def staged_batches(self, owner_id):  # noqa: ARG002
            raise RuntimeError("stager down")

    h.client.app.state.review = sb.ReviewSources(batches=Boom(), decisions=None)
    with pytest.raises(RuntimeError, match="stager down"):
        h.client.get(sb.LIST_PATH, headers=AUTH)


def test_list_needs_the_widget_token(h: Harness) -> None:
    assert h.client.get(sb.LIST_PATH).status_code == 401


def test_get_never_writes(h: Harness) -> None:
    h.rows()
    h.rows()
    assert h.conn.rows == [] and h.conn.commits == 0
    assert not [s for s in h.conn.log if s.startswith("INSERT")]


def test_a_batch_that_cannot_replace_holdings_is_marked(h: Harness) -> None:
    h.source.batches[0] = staged(snapshot(completeness="partial"))
    assert h.row("positions")["review_state"].startswith("not publishable")


# -- owner decisions ------------------------------------------------------------


def _ids(h: Harness) -> dict[str, dict]:
    return {r["resource"]: r for r in h.rows()}


def test_owner_approves_the_exact_candidate(h: Harness) -> None:
    row = _ids(h)["activities"]
    res = h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["rows"] == 3
    c = activities()
    refs = {c.revision_ref(r) for r in c.rows}
    owner = [r for r in h.conn.rows if r["decided_by"] == "owner"]
    assert {r["candidate_ref"] for r in owner} == refs
    assert all(r["review"] == c.candidate_sha256 for r in owner)
    assert h.row("activities")["review_state"] == "approved"
    _assert_no_canaries(res.text)


def test_changed_candidate_refuses_the_approval(h: Harness) -> None:
    row = _ids(h)["activities"]
    # the stager replaced the batch (a correction arrived) after the owner looked
    h.source.batches[1] = staged(activities(rows=(act_row("tx-1"), act_row("tx-9"))))
    res = h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "candidate_changed"
    assert h.conn.rows == []


def test_widened_batch_invalidates_an_earlier_approval(h: Harness) -> None:
    row = _ids(h)["activities"]
    h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    wider = activities(rows=(*activities().rows, act_row("tx-4")))
    h.source.batches[1] = staged(wider)
    after = h.row("activities")
    assert after["candidate_sha256"] != row["candidate_sha256"]
    assert after["review_state"] == (
        "approval invalidated: candidate changed (3 of 4 rows approved)"
    )


def test_policy_change_invalidates_an_approval(h: Harness) -> None:
    row = _ids(h)["positions"]
    h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert h.row("positions")["review_state"] == "approved"
    h.conn.epochs[OWNER].append(2)  # consent scope widened or mapping changed
    assert h.row("positions")["review_state"] == (
        "approval invalidated: policy changed since approval"
    )
    res = h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "policy_epoch_changed"


@pytest.mark.parametrize(
    ("action", "state"),
    [
        (
            "hold",
            "held by owner (final for this candidate unless the owner releases it)",
        ),
        ("reject", "rejected by owner"),
    ],
)
def test_hold_and_reject(h: Harness, action, state) -> None:
    row = _ids(h)["positions"]
    res = h.decide(
        h.login(),
        row["batch_id"],
        {
            "action": action,
            "candidate_sha256": row["candidate_sha256"],
            "confirm_final": True,
        },
    )
    assert res.status_code == 200, res.text
    assert h.row("positions")["review_state"] == state
    again = h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert again.status_code == 409
    assert again.json()["detail"]["reason"] == "owner_hold_or_rejection"


def test_owner_release_reopens_the_held_candidate(h: Harness) -> None:
    """#1626 option b: the owner releases a hold for the same candidate hash."""
    row = _ids(h)["positions"]
    sha, bid = row["candidate_sha256"], row["batch_id"]
    early = h.decide(h.login(), bid, {"action": "release", "candidate_sha256": sha})
    assert early.status_code == 409
    assert early.json()["detail"]["reason"] == "no_owner_hold"
    held = {"action": "hold", "candidate_sha256": sha, "confirm_final": True}
    assert h.decide(h.login(), bid, held).status_code == 200
    assert h.row("positions")["next_action"].startswith("release the hold")
    res = h.decide(h.login(), bid, {"action": "release", "candidate_sha256": sha})
    assert res.status_code == 200, res.text
    assert res.json()["decision"] == "released"
    assert h.row("positions")["review_state"] == "awaiting owner review"
    ok = h.decide(h.login(), bid, {"action": "approve", "candidate_sha256": sha})
    assert ok.status_code == 200, ok.text
    assert h.row("positions")["review_state"] == "approved"


def test_released_holds_of_two_hashes_no_longer_show_held(h: Harness) -> None:
    """#1626 review: hold A, release A, hold B, release B -> B is reviewable."""
    row = _ids(h)["activities"]

    def hold_release(sha: str, bid: str) -> None:
        held = {"action": "hold", "candidate_sha256": sha, "confirm_final": True}
        assert h.decide(h.login(), bid, held).status_code == 200
        rel = {"action": "release", "candidate_sha256": sha}
        assert h.decide(h.login(), bid, rel).status_code == 200

    hold_release(row["candidate_sha256"], row["batch_id"])
    wider = activities(rows=(*activities().rows, act_row("tx-4")))
    h.source.batches[1] = staged(wider)
    after = h.row("activities")
    assert after["candidate_sha256"] != row["candidate_sha256"]
    held = {
        "action": "hold",
        "candidate_sha256": after["candidate_sha256"],
        "confirm_final": True,
    }
    assert h.decide(h.login(), after["batch_id"], held).status_code == 200
    assert h.row("activities")["review_state"].startswith("held by owner")
    rel = {"action": "release", "candidate_sha256": after["candidate_sha256"]}
    assert h.decide(h.login(), after["batch_id"], rel).status_code == 200
    final = h.row("activities")
    assert not final["review_state"].startswith("held by owner")
    assert not final["next_action"].startswith("release the hold")


def test_partial_snapshot_cannot_be_approved(h: Harness) -> None:
    h.source.batches[0] = staged(snapshot(completeness="partial"))
    row = _ids(h)["positions"]
    res = h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "not_publishable"
    assert h.conn.rows == []


@pytest.mark.parametrize("drop", ["cookie", "csrf"])
def test_decision_needs_owner_session_and_csrf(h: Harness, drop) -> None:
    row = _ids(h)["positions"]
    headers = h.login()
    if drop == "cookie":
        headers.pop("Cookie")
    else:
        headers.pop(owner_auth.CSRF_HEADER)
    res = h.decide(
        headers,
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 403
    assert (
        h.conn.rows == []
        and h.conn.log == []
        or not [s for s in h.conn.log if s.startswith("INSERT")]
    )


def test_forged_csrf_is_refused(h: Harness) -> None:
    row = _ids(h)["positions"]
    headers = {**h.login(), owner_auth.CSRF_HEADER: "forged"}
    res = h.decide(
        headers,
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 403 and h.conn.rows == []


def test_widget_token_alone_cannot_decide(h: Harness) -> None:
    row = _ids(h)["positions"]
    res = h.decide(
        AUTH,
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    assert res.status_code == 403 and h.conn.rows == []


def test_owner_is_the_sessions_not_the_bodys(h: Harness) -> None:
    row = _ids(h)["positions"]
    res = h.decide(
        h.login(),
        row["batch_id"],
        {
            "action": "approve",
            "candidate_sha256": row["candidate_sha256"],
            "owner_id": "someone-else",
        },
    )
    assert res.status_code == 200
    assert {r["owner_id"] for r in h.conn.rows} == {OWNER}


def test_get_on_the_decision_route_is_not_a_mutation(h: Harness) -> None:
    row = _ids(h)["positions"]
    res = h.client.get(
        sb.DECISION_PATH.format(batch_id=row["batch_id"]), headers=h.login()
    )
    assert res.status_code in (404, 405)
    assert h.conn.rows == []


@pytest.mark.parametrize(
    "body",
    [
        {"action": "publish", "candidate_sha256": "a" * 64},
        {"action": "approve"},
        {"action": "approve", "candidate_sha256": "A" * 64},
        {"action": "approve", "candidate_sha256": 5},
        {"candidate_sha256": "a" * 64},
    ],
)
def test_bad_bodies_are_rejected(h: Harness, body) -> None:
    row = _ids(h)["positions"]
    res = h.decide(h.login(), row["batch_id"], body)
    assert res.status_code == 422 and h.conn.rows == []


def test_unknown_batch_is_not_found(h: Harness) -> None:
    headers = h.login()
    body = {"action": "approve", "candidate_sha256": "a" * 64}
    assert h.decide(headers, "batch_" + "0" * 24, body).status_code == 404
    assert h.decide(headers, "../etc", body).status_code == 404


def test_unknown_provider_is_not_found(h: Harness) -> None:
    res = h.client.get("/advisor/connectors/ibkr/sync-batches", headers=AUTH)
    assert res.status_code == 404


def test_store_outage_is_503_and_logs_class_only(h: Harness, caplog) -> None:
    h.conn.fail_on = "INSERT INTO"
    row = _ids(h)["activities"]
    with caplog.at_level(logging.DEBUG):
        res = h.decide(
            h.login(),
            row["batch_id"],
            {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
        )
    assert res.status_code == 503
    _assert_no_canaries(caplog.text + res.text)
    assert row["candidate_sha256"] not in caplog.text


def test_logs_carry_no_values_or_identifiers(h: Harness, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        rows = h.rows()
        h.decide(
            h.login(),
            rows[0]["batch_id"],
            {
                "action": "hold",
                "candidate_sha256": rows[0]["candidate_sha256"],
                "confirm_final": True,
            },
        )
    _assert_no_canaries(caplog.text)
    assert ACCOUNT not in caplog.text


def test_routes_are_provider_templates(h: Harness) -> None:
    paths = {getattr(r, "path", "") for r in h.client.app.routes}
    assert sb.LIST_ROUTE in paths and sb.DECISION_ROUTE in paths


def test_staged_batch_view_does_not_mutate_the_candidate() -> None:
    c = activities()
    before = c.candidate_sha256
    sb.batch_row(staged(c), None, now=NOW)
    assert replace(c).candidate_sha256 == before


def test_narrowed_or_restamped_batch_is_not_shown_approved(h: Harness) -> None:
    """Same row refs under another candidate hash: the approval is not reused."""
    row = _ids(h)["activities"]
    h.decide(
        h.login(),
        row["batch_id"],
        {"action": "approve", "candidate_sha256": row["candidate_sha256"]},
    )
    # same revisions, new adapter version: new candidate hash, same refs
    h.source.batches[1] = staged(activities(adapter_version="snaptrade-adapter/2"))
    after = h.row("activities")
    assert after["candidate_sha256"] != row["candidate_sha256"]
    assert after["review_state"] == (
        "approval invalidated: candidate changed "
        "(rows approved under another candidate)"
    )


@pytest.mark.parametrize("confirm", [None, False, "true", 1])
def test_hold_needs_an_explicit_final_confirmation(h: Harness, confirm) -> None:
    row = _ids(h)["positions"]
    body = {"action": "hold", "candidate_sha256": row["candidate_sha256"]}
    if confirm is not None:
        body["confirm_final"] = confirm
    res = h.decide(h.login(), row["batch_id"], body)
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "confirm_required"
    assert "final for this candidate" in res.json()["message"]
    assert h.conn.rows == []
    assert h.row("positions")["review_state"] == "awaiting owner review"
    assert (
        "hold (final for this candidate unless the owner releases it)"
        in h.row("positions")["next_action"]
    )


def test_widget_names_the_hold_as_final() -> None:
    assert "final for this" in widgets_manifest()[sb.WIDGET_ID]["description"]


# ---- _find: newest candidate of a slot, whatever the source order (#1626) -------


def _slot(h: Harness, *batches) -> str:
    h.source.batches[1:] = list(batches)
    ids = {sb.batch_id(b.candidate) for b in batches}
    assert len(ids) == 1  # one slot: same owner, account, resource, as-of
    return ids.pop()


def test_find_picks_the_newest_candidate_in_a_slot(h: Harness) -> None:
    old = activities()
    new = activities(
        rows=(*activities().rows, act_row("tx-4")), observed_at=T0.replace(hour=23)
    )
    handle = _slot(h, staged(old), staged(new))  # oldest first on purpose
    headers = h.login()
    res = h.decide(
        headers, handle, {"action": "approve", "candidate_sha256": old.candidate_sha256}
    )
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "candidate_changed"
    assert h.conn.rows == []
    res = h.decide(
        headers, handle, {"action": "approve", "candidate_sha256": new.candidate_sha256}
    )
    assert res.status_code == 200, res.text
    assert res.json()["rows"] == 4
    assert {r["review"] for r in h.conn.rows} == {new.candidate_sha256}


def test_find_refuses_two_newest_candidates_in_a_slot(h: Harness) -> None:
    a = activities()
    b = activities(rows=(act_row("tx-1"),))  # same retrieval time, other content
    handle = _slot(h, staged(a), staged(b))
    for c in (a, b):
        res = h.decide(
            h.login(),
            handle,
            {"action": "approve", "candidate_sha256": c.candidate_sha256},
        )
        assert res.status_code == 409
        assert res.json()["detail"]["reason"] == "ambiguous_batch"
    assert h.conn.rows == []


def test_find_accepts_the_same_candidate_listed_twice(h: Harness) -> None:
    c = activities()
    handle = _slot(h, staged(c), staged(c))
    res = h.decide(
        h.login(), handle, {"action": "approve", "candidate_sha256": c.candidate_sha256}
    )
    assert res.status_code == 200, res.text


# ---- the list applies the same slot rule; naive retrieval times (#1626) --------


def _activity_rows(h: Harness) -> dict[str, dict]:
    return {r["candidate_sha256"]: r for r in h.rows() if r["resource"] == "activities"}


def test_list_marks_a_superseded_candidate_without_an_approve_action(
    h: Harness,
) -> None:
    old = activities()
    new = activities(
        rows=(*activities().rows, act_row("tx-4")), observed_at=T0.replace(hour=23)
    )
    _slot(h, staged(new), staged(old))  # newest first: order must not matter
    rows = _activity_rows(h)
    assert rows[old.candidate_sha256]["review_state"] == sb.SUPERSEDED
    assert rows[old.candidate_sha256]["next_action"] == "no action available"
    assert rows[new.candidate_sha256]["review_state"] == "awaiting owner review"
    assert "approve" in rows[new.candidate_sha256]["next_action"]


def test_list_marks_two_newest_candidates_ambiguous(h: Harness) -> None:
    a = activities()
    b = activities(rows=(act_row("tx-1"),))
    _slot(h, staged(a), staged(b))
    rows = _activity_rows(h)
    for c in (a, b):
        assert rows[c.candidate_sha256]["review_state"] == sb.AMBIGUOUS
        assert "approve" not in rows[c.candidate_sha256]["next_action"]


def test_list_shows_the_same_candidate_twice_as_current(h: Harness) -> None:
    c = activities()
    _slot(h, staged(c), staged(c))
    states = [r["review_state"] for r in h.rows() if r["resource"] == "activities"]
    assert states == ["awaiting owner review", "awaiting owner review"]


def test_naive_retrieval_time_is_refused_not_read_as_local(h: Harness) -> None:
    naive = activities(observed_at=T0.replace(hour=22, tzinfo=None))
    with pytest.raises(ValueError, match="naive_timestamp"):
        sb._retrieved(staged(naive))  # pylint: disable=protected-access
    handle = _slot(h, staged(naive), staged(activities(rows=(act_row("tx-1"),))))
    rows = [r for r in h.rows() if r["resource"] == "activities"]
    assert {r["review_state"] for r in rows} == {sb.NOT_REVIEWABLE}
    assert all("approve" not in r["next_action"] for r in rows)
    assert {r["retrieved_at"] for r in rows} >= {"unknown"}
    res = h.decide(
        h.login(),
        handle,
        {"action": "approve", "candidate_sha256": naive.candidate_sha256},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["reason"] == "naive_timestamp"
    assert h.conn.rows == []

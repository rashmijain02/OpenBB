"""Advisor report preview, export approval queue and export (#1516, AC-25 part b)."""

# ruff: noqa: D103, S608

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    intake,
    migrate_report_exports,
    report_exports,
    reports,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest

FIX = Path(__file__).parent / "fixtures"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BAD = {"Authorization": "Bearer wrong"}
ROOT = Path(__file__).resolve().parents[5]
BASE = (FIX / "bofa_checking_synthetic.csv").read_bytes()
RAW_ACCOUNT = "1234567890"
OWNER = "Synth Owner"
PREVIEW = "/advisor/reports/preview"
QUEUE = "/advisor/reports/exports"
REQUEST = "/advisor/reports/exports/request"
APPROVE = "/advisor/reports/exports/approve"
DOWNLOAD = "/advisor/reports/exports/download"


@pytest.fixture
def wiz(tmp_path: Path, monkeypatch) -> Wizard:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.delenv(intake.EXPECTED_DOCS_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("DB_HOST", "127.0.0.1:1")
    monkeypatch.setenv("MYSQL_HOST", "127.0.0.1:1")
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    return Wizard(store, sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite")))


@pytest.fixture
def client(wiz: Wizard) -> TestClient:
    return TestClient(create_app(wiz))


def accept(client: TestClient, data: bytes = BASE) -> None:
    meta = json.dumps({"name": "f.csv", "data": base64.b64encode(data).decode()})
    body = {
        "document": "bofa:checking",
        "file": meta,
        "account_label": f"Checking {RAW_ACCOUNT}",
        "owner": OWNER,
    }
    res = client.post("/upload", json=body, headers=AUTH)
    assert res.status_code == 200, res.text
    upload_id = res.json()["upload_id"]
    res = client.post(
        "/decide", json={"accept": True, "upload_id": upload_id}, headers=AUTH
    )
    assert res.status_code == 200, res.text


def run_id(client: TestClient, wiz: Wizard, report_type: str = "cpa_package") -> str:
    accept(client)
    return reports.record_run(
        wiz.store, wiz.target, view="intake", report_type=report_type
    )


def request_export(client: TestClient, rid: str, fmt: str = "csv") -> str:
    res = client.post(REQUEST, json={"report_id": rid, "format": fmt}, headers=AUTH)
    assert res.status_code == 200, res.text
    return res.json()["export_id"]


def approve(client: TestClient, export_id: str, role: str = "owner"):
    return client.post(
        APPROVE, json={"export_id": export_id, "role": role}, headers=AUTH
    )


def export_rows(wiz: Wizard) -> list[tuple]:
    return wiz.target.read_rows(
        "SELECT export_id, state, approved_role, approved_at, file_sha256 "
        f"FROM {migrate_report_exports.EXPORT_TABLE}"
    )


def exports_dir(wiz: Wizard) -> Path:
    return Path(wiz.store.root) / "exports"


def files(wiz: Wizard) -> list[str]:
    path = exports_dir(wiz)
    return sorted(p.name for p in path.iterdir()) if path.is_dir() else []


# -- token gate ---------------------------------------------------------------
def test_routes_are_token_gated(client: TestClient, wiz: Wizard, monkeypatch) -> None:
    rid = run_id(client, wiz)
    for route in (PREVIEW, QUEUE, "/options/export_reports"):
        assert client.get(route, params={"report_id": rid}).status_code == 403
        assert client.get(route, headers=BAD).status_code == 403, route
        res = client.get(route, params={"report_id": rid}, headers=AUTH)
        assert res.status_code == 200, route
    for route, body in ((REQUEST, {"report_id": rid}), (APPROVE, {"export_id": "x"})):
        assert client.post(route, json=body).status_code == 403, route
        assert client.post(route, json=body, headers=BAD).status_code == 403, route
    assert client.get(DOWNLOAD, params={"export_id": "x"}).status_code == 403
    assert client.get(DOWNLOAD, headers=BAD).status_code == 403
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(PREVIEW, headers=AUTH).status_code == 503
    assert (
        client.post(APPROVE, json={"export_id": "x"}, headers=AUTH).status_code == 503
    )
    assert client.get(DOWNLOAD, headers=AUTH).status_code == 503


# -- preview --------------------------------------------------------------------
def test_preview_shows_recipient_and_fields_masked_and_not_persisted(
    client: TestClient, wiz: Wizard
) -> None:
    rid = run_id(client, wiz)
    before = export_rows(wiz)
    res = client.get(PREVIEW, params={"report_id": rid}, headers=AUTH)
    assert res.status_code == 200
    text = res.json()
    assert rid in text
    assert "**Recipient:** CPA" in text
    # Sections are the view's widgets read live; fields are listed per section.
    assert "| Intake Queue | included |" in text and "##### Intake Queue" in text
    assert "Fields:" in text
    assert RAW_ACCOUNT not in text and "****7890" in text
    # Read-only: no export row and no file.
    assert export_rows(wiz) == before
    assert files(wiz) == []


def test_preview_without_report_asks_for_one(client: TestClient) -> None:
    res = client.get(PREVIEW, headers=AUTH)
    assert res.status_code == 200
    assert "Choose a generated report" in res.json()


def test_preview_unknown_report_is_404(client: TestClient) -> None:
    res = client.get(PREVIEW, params={"report_id": "RPT-nope"}, headers=AUTH)
    assert res.status_code == 404


def test_mask_value_masks_split_account_numbers_but_keeps_dates_and_hashes() -> None:
    mask = report_exports.mask_value
    assert mask("Brokerage 4111-1111-1111-1111") == "Account (****1111)"
    assert mask("1234 5678") == "Account (****5678)"
    assert mask("1.234.567") == "Account (****4567)"
    assert mask("Checking 7890") == "Checking 7890"
    assert mask("2026-12-01") == "2026-12-01"
    assert mask("a" * 64) == "a" * 64
    assert mask(12345.5) == 12345.5
    assert mask(None) is None


def test_sections_honest_states() -> None:
    catalog = {
        "adv_doc_kpis": {"name": "KPIs", "endpoint": "w/kpis"},
        "adv_doc_queue": {"name": "Queue", "endpoint": "w/queue"},
        "adv_doc_lineage": {"name": "Lineage", "endpoint": "w/lineage"},
    }

    def fetch(endpoint: str, params: dict) -> object:
        if endpoint == "w/kpis":
            return [{"label": "Acct 1234-5678-9012", "value": 3}]
        if endpoint == "w/queue":
            return []
        raise RuntimeError("down")

    run = {"view": "intake", "as_of": "2026-12-01", "household": ""}
    secs = {s["widget_id"]: s for s in report_exports.sections(run, catalog, fetch)}
    assert secs["adv_doc_kpis"]["status"] == "included"
    assert secs["adv_doc_kpis"]["rows"] == [{"label": "Account (****9012)", "value": 3}]
    assert secs["adv_doc_kpis"]["fields"] == ["label", "value"]
    assert secs["adv_doc_queue"]["status"] == "missing"
    assert secs["adv_doc_queue"]["row_count"] == 0
    assert secs["adv_doc_lineage"]["status"] == "unavailable"
    # Not served by this backend: unavailable, never an empty table.
    assert secs["adv_doc_missing"]["status"] == "unavailable"
    assert secs["adv_doc_missing"]["row_count"] is None


# -- queue, approval, export ------------------------------------------------------
def test_request_queue_approve_download(
    client: TestClient, wiz: Wizard, caplog
) -> None:
    rid = run_id(client, wiz)
    export_id = request_export(client, rid)
    # Requesting the same pending export again returns it (one queue entry).
    assert request_export(client, rid) == export_id
    queue = client.get(QUEUE, headers=AUTH).json()
    assert [(q["export_id"], q["state"]) for q in queue] == [(export_id, "pending")]
    assert queue[0]["report_id"] == rid and queue[0]["recipient"] == "CPA"
    assert files(wiz) == []

    with caplog.at_level("INFO", logger="portfolio_utils.import_wizard"):
        res = approve(client, export_id, role="advisor")
        assert res.status_code == 200, res.text
        sha = res.json()["sha256"]
        # One file, named by its hash: no account number or name.
        assert files(wiz) == [f"{sha}.csv"]
        data = (exports_dir(wiz) / f"{sha}.csv").read_bytes()
        assert hashlib.sha256(data).hexdigest() == sha
        assert RAW_ACCOUNT.encode() not in data and b"****7890" in data
        ((eid, state, role, approved_at, fsha),) = export_rows(wiz)
        assert (eid, state, role, fsha) == (export_id, "approved", "advisor", sha)
        assert approved_at
        # The queue lists pending exports only.
        assert client.get(QUEUE, headers=AUTH).json() == []

        dl = client.get(DOWNLOAD, params={"export_id": export_id}, headers=AUTH)
    assert dl.status_code == 200
    assert dl.content == data
    assert dl.headers["content-disposition"] == f'attachment; filename="{sha}.csv"'
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in dl.headers["cache-control"]
    logged = wiz.target.read_rows(
        "SELECT export_id, file_sha256 FROM " f"{migrate_report_exports.DOWNLOAD_TABLE}"
    )
    assert logged == [(export_id, sha)]
    text = caplog.text
    assert f"download {export_id} {sha}" in text
    assert "Synth" not in text and RAW_ACCOUNT not in text and "7890" not in text


def test_second_approval_is_refused_and_file_written_once(
    client: TestClient, wiz: Wizard
) -> None:
    rid = run_id(client, wiz)
    export_id = request_export(client, rid, "md")
    first = approve(client, export_id)
    assert first.status_code == 200
    written = files(wiz)
    assert len(written) == 1 and written[0].endswith(".md")
    again = approve(client, export_id)
    assert again.status_code == 409
    assert files(wiz) == written
    assert [r[2] for r in export_rows(wiz)] == ["owner"]


def test_approve_unknown_or_bad_ids(client: TestClient) -> None:
    assert approve(client, "EXP-0000000000000000").status_code == 404
    assert approve(client, "../../etc/passwd").status_code == 422
    res = client.post(
        APPROVE, json={"export_id": "EXP-0000000000000000", "role": "x"}, headers=AUTH
    )
    assert res.status_code == 422


def test_request_rejects_unknown_report_and_format(
    client: TestClient, wiz: Wizard
) -> None:
    rid = run_id(client, wiz)
    bad_fmt = {"report_id": rid, "format": "exe"}
    assert client.post(REQUEST, json=bad_fmt, headers=AUTH).status_code == 422
    unknown = {"report_id": "RPT-2026-01-01-x-00000000"}
    assert client.post(REQUEST, json=unknown, headers=AUTH).status_code == 404


def test_download_only_for_approved_unexpired(client: TestClient, wiz: Wizard) -> None:
    rid = run_id(client, wiz)
    export_id = request_export(client, rid)
    params = {"export_id": export_id}
    assert client.get(DOWNLOAD, params=params, headers=AUTH).status_code == 409
    nope = {"export_id": "EXP-0000000000000000"}
    assert client.get(DOWNLOAD, params=nope, headers=AUTH).status_code == 404
    assert approve(client, export_id).status_code == 200
    conn = wiz.target.connect()
    conn.execute(
        f"UPDATE {migrate_report_exports.EXPORT_TABLE} "
        "SET expires_at = '2000-01-01 00:00:00'"
    )
    conn.commit()
    conn.close()
    assert client.get(DOWNLOAD, params=params, headers=AUTH).status_code == 410


def test_download_never_leaves_the_exports_dir(client: TestClient, wiz: Wizard) -> None:
    rid = run_id(client, wiz)
    export_id = request_export(client, rid)
    assert approve(client, export_id).status_code == 200
    secret = Path(wiz.store.root) / "secret.csv"
    secret.write_text("private")
    conn = wiz.target.connect()
    conn.execute(
        f"UPDATE {migrate_report_exports.EXPORT_TABLE} SET file_sha256 = ?",
        ("../secret",),
    )
    conn.commit()
    conn.close()
    res = client.get(DOWNLOAD, params={"export_id": export_id}, headers=AUTH)
    assert res.status_code == 410
    assert b"private" not in res.content
    with pytest.raises(report_exports.ExportError):
        report_exports.export_path(wiz.store, "../secret", "csv")


# -- retention ----------------------------------------------------------------------
def test_prune_deletes_exports_older_than_30_days(
    client: TestClient, wiz: Wizard
) -> None:
    rid = run_id(client, wiz)
    old_id = request_export(client, rid)
    old_sha = approve(client, old_id).json()["sha256"]
    new_id = request_export(client, rid, "md")
    new_sha = approve(client, new_id).json()["sha256"]
    folder = exports_dir(wiz)
    stale = time.time() - 31 * 86400
    os.utime(folder / f"{old_sha}.csv", (stale, stale))
    other = folder / "README.txt"
    other.write_text("not an export")
    os.utime(other, (stale, stale))

    dry = report_exports.prune(wiz.store, wiz.target, dry_run=True)
    assert dry["deleted"] == 1 and (folder / f"{old_sha}.csv").exists()

    done = report_exports.prune(wiz.store, wiz.target)
    assert done["deleted"] == 1
    assert {p.name for p in folder.iterdir()} == {"README.txt", f"{new_sha}.md"}
    states = {r[0]: r[1] for r in export_rows(wiz)}
    assert states == {old_id: "expired", new_id: "approved"}
    gone = client.get(DOWNLOAD, params={"export_id": old_id}, headers=AUTH)
    assert gone.status_code == 410


def test_prune_command_and_cron_are_wired() -> None:
    remote = (ROOT / "deploy/docker/remote.sh").read_text(encoding="utf-8")
    assert "prune-exports) cmd_prune_exports" in remote
    assert "portfolio_utils.import_wizard.prune_exports" in remote
    assert "# openbb-prune-exports" in remote


# -- migration ----------------------------------------------------------------------
def test_migration_is_dry_run_and_create_if_not_exists_only(capsys) -> None:
    def no_connect(_db: str) -> None:
        raise AssertionError("dry run must not connect")

    assert migrate_report_exports.run(["--database", "synth"], no_connect) == 0
    out = capsys.readouterr().out
    assert "dry run" in out
    for ddl in migrate_report_exports.EXPORT_TABLE_DDL:
        assert ddl.startswith("CREATE TABLE IF NOT EXISTS")
        for word in ("DROP", "ALTER", "DELETE", "TRUNCATE"):
            assert word not in ddl.upper()


# -- widgets ------------------------------------------------------------------------
def test_preview_and_approvals_widgets_are_served_real() -> None:
    served = widgets_manifest()
    for wid in ("adv_rep_preview", "adv_rep_approvals"):
        assert wid in served, wid
        assert not served[wid]["name"].startswith("MOCK")
        assert served[wid]["source"] == "import-wizard"
    assert served["adv_rep_preview"]["type"] == "markdown"
    assert served["adv_rep_approvals"]["endpoint"] == QUEUE.lstrip("/")


# -- symlink refusal and CSV formula guard --------------------------------------------
def _symlink_or_skip(link: Path, target: Path, directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here (privileges?): {exc}")


SHA = "a" * 64


def test_export_path_refuses_symlinked_file(wiz: Wizard, tmp_path: Path) -> None:
    outside = tmp_path / "outside.csv"
    outside.write_text("private")
    folder = report_exports.exports_dir(wiz.store)
    _symlink_or_skip(folder / f"{SHA}.csv", outside)
    with pytest.raises(report_exports.ExportError):
        report_exports.export_path(wiz.store, SHA, "csv")


def test_export_path_refuses_symlinked_exports_dir(wiz: Wizard, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / f"{SHA}.csv").write_text("private")
    link = Path(wiz.store.root) / "exports"
    if link.exists():
        link.rmdir()
    _symlink_or_skip(link, elsewhere, directory=True)
    with pytest.raises(report_exports.ExportError):
        report_exports.export_path(wiz.store, SHA, "csv")


def test_csv_text_does_not_prefix_numbers_but_guards_strings() -> None:
    from decimal import Decimal

    for num in (-5, -5.5, Decimal("-5.25"), 7):
        assert report_exports._csv_text(num) == str(num)
    for text in ("=1+1", "+1", "-5", "@x", "\tx", "\rx"):
        assert report_exports._csv_text(text) == "'" + text
    assert report_exports._csv_text(None) == ""

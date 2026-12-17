"""FS-013 (#1554): source-mirror repository, offline against a fake DB-API DB.

The fake (``mirror_fakedb``) is SQLite with real transaction semantics and a
schema generated from the FS-010 DDL module. Live MySQL behaviour (triggers,
strict mode) is covered by ``tests/snaptrade_integration``.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import ast
import copy
import hashlib
import json
import logging
import os
from decimal import Decimal
from pathlib import Path

import pytest
from portfolio_utils.snaptrade_cache import repository as repo_mod
from portfolio_utils.snaptrade_cache.repository import (
    FetchCompleteness,
    IncompleteSyncRun,
    MirrorRepository,
    MirrorTargetError,
    MirrorWriteError,
    Page,
    PayloadIntegrityError,
    SanitizationError,
    StoragePolicy,
    StorageThresholdExceeded,
)

from .isolation import CANARY_AMOUNT, CANARY_SECRETS, CANARY_SYMBOL, load_fixture
from .mirror_fakedb import FakeMirrorDB

ACCOUNT = "00000000-0000-4000-8000-000000000104"
BINDING = "11111111-1111-4111-8111-111111111111"
POLICY = "22222222-2222-4222-8222-222222222222"
SIGNED_URL = (
    "https://statements.example.invalid/s.pdf?X-Amz-Credential=abc"
    f"&X-Amz-Signature={CANARY_SECRETS[2]}&X-Amz-Expires=300"
)


class StaticKeys:
    """Test KeyProvider: random keys per test, never from the environment."""

    def __init__(self, enc: bytes | None = None, addr: bytes | None = None) -> None:
        self._enc = enc if enc is not None else os.urandom(32)
        self._addr = addr if addr is not None else os.urandom(32)

    def active_key_id(self) -> str:
        return "k1"

    def encryption_key(self, key_id: str) -> bytes:
        if key_id != "k1":
            raise KeyError("unknown key id")
        return self._enc

    def addressing_key(self) -> bytes:
        return self._addr


@pytest.fixture
def db(tmp_path: Path) -> FakeMirrorDB:
    return FakeMirrorDB(tmp_path / "mirror.sqlite")


@pytest.fixture
def keys() -> StaticKeys:
    return StaticKeys()


@pytest.fixture
def repo(db: FakeMirrorDB, keys: StaticKeys) -> MirrorRepository:
    return MirrorRepository(db.connect, keys, StoragePolicy(capacity_bytes=10**12))


@pytest.fixture
def run_id(repo: MirrorRepository) -> str:
    return repo.start_sync_run(
        binding_id=BINDING,
        consent_policy_id=POLICY,
        policy_epoch=1,
        requested_by="owner",
        scope={"resources": ["positions_all", "balances_v2"]},
    )


def _positions_body() -> dict:
    return load_fixture("positions/positions_all.json")


def _write_positions(repo, run_id, body=None, *, expected=1, complete=True, pages=None):
    pages = pages or [
        Page(
            body=body if body is not None else _positions_body(),
            operation="get_positions",
            request_params={"accountId": "local-account-1"},
        )
    ]
    return repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="positions_all",
        pages=pages,
        completeness=FetchCompleteness(complete=complete, expected_pages=expected),
        schema_version="snaptrade-openapi-test",
        adapter_version="fs-007/test",
    )


def _write_balances(repo, run_id, body=None):
    return repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id=ACCOUNT,
        resource="balances_v2",
        pages=[
            Page(
                body=body
                or load_fixture("balances_v2/balances_v2_cash_only_multicurrency.json"),
                operation="get_balances",
            )
        ],
        completeness=FetchCompleteness(complete=True, expected_pages=1),
        schema_version="snaptrade-openapi-test",
        adapter_version="fs-007/test",
    )


_EVIDENCE = (
    "source_snapshot_batches",
    "source_payloads",
    "source_payload_observations",
    "source_position_snapshots",
    "source_balance_snapshots",
    "source_fetch_coverage",
)


# ---- atomic batch commit -------------------------------------------------------


def test_complete_batch_is_one_transaction_with_coverage(db, repo, run_id):
    before_conn, before_commits = db.connections, db.commits
    result = _write_positions(repo, run_id)

    assert db.connections - before_conn == 1  # one connection per transaction
    assert db.commits - before_commits == 1
    assert db.open_connections == 0
    assert result.success and result.completion_state == "complete"
    (batch,) = db.rows("source_snapshot_batches", "id = ?", (result.batch_id,))
    assert batch["committed_at"] is not None
    assert batch["completion_state"] == "complete"
    assert batch["page_count"] == 1
    positions = db.rows("source_position_snapshots", "batch_id = ?", (batch["id"],))
    assert batch["row_count"] == len(positions) == result.row_count > 0
    (cov,) = db.rows("source_fetch_coverage", "batch_id = ?", (batch["id"],))
    assert cov["state"] == "complete" and cov["page_count"] == 1
    assert len(db.rows("source_payload_observations")) == 1


@pytest.mark.parametrize(
    "fail_on",
    [
        "INSERT INTO source_position_snapshots",
        "INSERT INTO source_fetch_coverage",
        "UPDATE source_snapshot_batches",
    ],
)
def test_failure_anywhere_before_commit_persists_nothing(db, repo, run_id, fail_on):
    db.fail_on = fail_on
    with pytest.raises(MirrorWriteError) as err:
        _write_positions(repo, run_id)
    assert err.value.error_class == "database_error"
    db.fail_on = None
    for table in _EVIDENCE:
        assert db.rows(table) == [], table
    assert db.open_connections == 0


def test_commit_follows_completeness_record_and_batch_seal(db, repo, run_id):
    start = len(db.events)
    _write_positions(repo, run_id)
    events = db.events[start:]
    commits = [i for i, (kind, _) in enumerate(events) if kind == "commit"]
    assert len(commits) == 1
    coverage = max(
        i for i, (k, s) in enumerate(events) if "INSERT INTO source_fetch_coverage" in s
    )
    seal = max(
        i for i, (k, s) in enumerate(events) if "UPDATE source_snapshot_batches" in s
    )
    last_child = max(
        i
        for i, (k, s) in enumerate(events)
        if "INSERT INTO source_position_snapshots" in s
    )
    assert last_child < coverage < seal < commits[0]


def test_partial_page_set_is_never_complete(db, repo, run_id):
    result = _write_positions(repo, run_id, expected=2)  # 1 of 2 pages arrived

    assert not result.success
    assert result.completion_state == "incomplete"
    (batch,) = db.rows("source_snapshot_batches")
    assert batch["completion_state"] == "incomplete"
    assert batch["row_count"] == 0
    assert db.rows("source_position_snapshots") == []
    (cov,) = db.rows("source_fetch_coverage")
    assert cov["state"] == "incomplete"
    # evidence of the partial fetch is still retained
    assert len(db.rows("source_payloads")) == 1
    with pytest.raises(IncompleteSyncRun):
        repo.complete_sync_run(run_id)
    (run,) = db.rows("source_sync_runs")
    assert run["state"] == "incomplete"


def test_adapter_reported_incomplete_is_not_complete(db, repo, run_id):
    result = _write_positions(repo, run_id, complete=False)
    assert result.completion_state == "incomplete"
    assert db.rows("source_position_snapshots") == []


def test_identical_pages_in_one_set_are_each_observed(db, repo, run_id):
    page = Page(body=_positions_body(), operation="get_positions")
    result = _write_positions(repo, run_id, pages=[page, page], expected=2)
    assert result.completion_state == "complete"  # two pages, same content
    obs = db.rows("source_payload_observations")
    assert len(obs) == 2 and len(db.rows("source_payloads")) == 1


def test_sync_run_completes_only_when_every_batch_is_complete(db, repo, run_id):
    _write_positions(repo, run_id)
    _write_balances(repo, run_id)
    assert repo.complete_sync_run(run_id) == "complete"
    (run,) = db.rows("source_sync_runs")
    assert run["state"] == "complete" and run["finished_at"] is not None


def test_sync_run_without_batches_is_not_complete(db, repo, run_id):
    with pytest.raises(IncompleteSyncRun):
        repo.complete_sync_run(run_id)


def test_empty_positions_is_complete_empty(db, repo, run_id):
    body = load_fixture("positions/positions_empty_complete.json")
    result = _write_positions(repo, run_id, body)
    assert result.completion_state == "complete_empty" and result.success
    (cov,) = db.rows("source_fetch_coverage")
    assert cov["state"] == "verified_empty"


def test_unnormalizable_payload_is_quarantined_not_dropped(db, repo, run_id):
    body = _positions_body()
    body["results"][1]["units"] = "not-a-number"
    result = _write_positions(repo, run_id, body)
    assert result.completion_state == "quarantined" and not result.success
    assert result.error_class == "normalization"
    assert db.rows("source_position_snapshots") == []
    assert len(db.rows("source_payloads")) == 1
    (cov,) = db.rows("source_fetch_coverage")
    assert cov["state"] == "error" and cov["error_class"] == "normalization"


# ---- typed rows -------------------------------------------------------------------


def test_position_rows_keep_exact_decimals_and_states(db, repo, run_id):
    result = _write_positions(repo, run_id)
    rows = db.rows("source_position_snapshots", "batch_id = ?", (result.batch_id,))
    by_id = {(r["remote_instrument_id"], r["position_discriminator"]): r for r in rows}
    # the duplicate instrument row gets its own discriminator, not dropped
    same = [r for (rid, _), r in by_id.items() if rid.endswith("-000000000301")]
    assert sorted(r["position_discriminator"] for r in same) == ["", "#2"]
    full = next(r for r in same if r["units_state"] == "value")
    assert Decimal(full["units"]) == Decimal("10.000000001")
    dup = next(r for r in same if r["units_state"] != "value")
    assert dup["units"] is None and dup["units_state"] == "absent"
    assert json.loads(dup["absent_fields"]) == ["cost_basis", "price", "units"]
    unsupported = by_id[("00000000-0000-4000-8000-000000000306", "")]
    assert unsupported["units_state"] == "null"
    assert unsupported["currency"] == "XXX"
    assert all(r["cost_basis_semantics"] == "unknown" for r in rows)


def test_balance_rows_keep_null_and_components_apart(db, repo, run_id):
    result = _write_balances(repo, run_id)
    rows = db.rows("source_balance_snapshots", "batch_id = ?", (result.batch_id,))
    got = {(r["component"], r["currency"]): r for r in rows}
    assert Decimal(got[("net_value", "USD")]["amount"]) == Decimal("1234.50")
    assert {c for (comp, c) in got if comp == "cash"} == {"USD", "EUR", "XXX"}
    assert ("buying_power", "USD") in got
    loans = got[("margin.loan_balances", "XXX")]
    assert loans["amount"] is None and loans["amount_state"] == "null"


# ---- payload encryption, addressing, fidelity -----------------------------------


def test_duplicate_currency_components_are_kept_apart(db, repo, run_id):
    body = load_fixture("balances_v2/balances_v2.json")
    result = repo.write_batch(
        run_id,
        binding_id=BINDING,
        remote_account_id=body["account_id"],
        resource="balances_v2",
        pages=[Page(body=body, operation="get_balances")],
        completeness=FetchCompleteness(complete=True, expected_pages=1),
        schema_version="s",
        adapter_version="a",
    )
    rows = db.rows("source_balance_snapshots", "batch_id = ?", (result.batch_id,))
    names = sorted(r["component"] for r in rows if r["currency"] == "USD")
    assert names == [
        "buying_power",
        "buying_power#2",
        "cash",
        "margin.loan_balances",
        "net_value",
    ]


def test_balances_for_another_account_are_quarantined(db, repo, run_id):
    body = load_fixture("balances_v2/balances_v2.json")  # a different account id
    assert _write_balances(repo, run_id, body).completion_state == "quarantined"


def test_payload_is_encrypted_and_hmac_addressed(db, repo, run_id, keys):
    _write_positions(repo, run_id)
    (payload,) = db.rows("source_payloads")
    blob = bytes(payload["ciphertext"])
    for canary in (CANARY_SYMBOL, CANARY_AMOUNT, "CANARY SYNTHETIC"):
        assert canary.encode() not in blob
    assert payload["key_id"] == "k1"
    assert payload["operation"] == "get_positions"
    plain = repo.read_payloads(db.rows("source_snapshot_batches")[0]["id"])[0].plaintext
    assert payload["content_hmac"] != hashlib.sha256(plain).hexdigest()
    assert payload["byte_length"] == len(plain)
    # a different addressing key gives a different address for the same bytes
    other = MirrorRepository(db.connect, StaticKeys(), StoragePolicy(10**12))
    assert other._cipher.address(plain) != payload["content_hmac"]


def test_unknown_fields_are_retained_in_payload(db, repo, run_id):
    body = _positions_body()
    body["zz_future_field"] = {"nested": ["kept", "1.000000000000000001"]}
    body["results"][0]["zz_unknown_leg"] = "kept-too"
    result = _write_positions(repo, run_id, body)
    (page,) = repo.read_payloads(result.batch_id)
    stored = json.loads(page.plaintext, parse_float=Decimal)
    assert stored["zz_future_field"] == {"nested": ["kept", "1.000000000000000001"]}
    assert stored["results"][0]["zz_unknown_leg"] == "kept-too"
    assert stored["results"][0]["units"] == "10.000000001"


def test_json_text_numbers_keep_their_exact_digits(db, repo, run_id):
    text = json.dumps(_positions_body()).replace('"price": "50.10"', '"price": 50.10')
    result = _write_positions(repo, run_id, text.encode())
    (page,) = repo.read_payloads(result.batch_id)
    assert b'"price":50.10' in page.plaintext


def test_float_bodies_are_refused(db, repo, run_id):
    body = _positions_body()
    body["results"][1]["price"] = 50.1
    with pytest.raises(SanitizationError):
        _write_positions(repo, run_id, body)
    assert db.rows("source_snapshot_batches") == []


def test_identical_pages_dedupe_and_every_observation_is_kept(db, repo, run_id):
    _write_positions(repo, run_id)
    run2 = repo.start_sync_run(
        binding_id=BINDING,
        consent_policy_id=POLICY,
        policy_epoch=1,
        requested_by="schedule",
        scope={},
    )
    second = _write_positions(repo, run2)
    assert second.payloads_reused == 1 and second.payloads_new == 0
    assert len(db.rows("source_payloads")) == 1
    assert len(db.rows("source_payload_observations")) == 2


def _erase_all_payloads(db) -> None:
    import sqlite3

    raw = sqlite3.connect(db.path)
    raw.execute(
        "UPDATE source_payloads SET ciphertext = X'', "
        "erased_at = '2026-12-17 00:00:00' WHERE erased_at IS NULL"
    )
    raw.commit()
    raw.close()


def _new_run(repo) -> str:
    return repo.start_sync_run(
        binding_id=BINDING,
        consent_policy_id=POLICY,
        policy_epoch=1,
        requested_by="schedule",
        scope={},
    )


def test_identical_page_after_erasure_stores_a_fresh_payload(db, repo, run_id):
    first = _write_positions(repo, run_id)
    _erase_all_payloads(db)
    (tomb,) = db.rows("source_payloads")
    second = _write_positions(repo, _new_run(repo))
    assert second.payloads_new == 1 and second.payloads_reused == 0
    payloads = db.rows("source_payloads")
    assert len(payloads) == 2
    fresh = next(p for p in payloads if p["id"] != tomb["id"])
    assert fresh["erased_at"] is None and fresh["content_hmac"] != tomb["content_hmac"]
    # the new batch links only the fresh row, never the tombstone
    linked = {
        o["payload_id"]
        for o in db.rows(
            "source_payload_observations", "batch_id = ?", (second.batch_id,)
        )
    }
    assert linked == {fresh["id"]}
    assert repo.rebuild(second.batch_id).matches_stored
    with pytest.raises(PayloadIntegrityError):
        repo.rebuild(first.batch_id)
    # later identical pages dedupe onto the fresh row
    third = _write_positions(repo, _new_run(repo))
    assert third.payloads_reused == 1 and third.payloads_new == 0
    assert len(db.rows("source_payloads")) == 2


def test_repeated_erasure_keeps_storing_fresh_payloads(db, repo, run_id):
    _write_positions(repo, run_id)
    for _ in range(3):
        _erase_all_payloads(db)
        result = _write_positions(repo, _new_run(repo))
        assert result.payloads_new == 1
        assert repo.rebuild(result.batch_id).matches_stored
    hmacs = [p["content_hmac"] for p in db.rows("source_payloads")]
    assert len(hmacs) == len(set(hmacs)) == 4


def test_payload_set_hmac_uses_the_stored_addresses(db, repo, run_id):
    _write_positions(repo, run_id)
    _erase_all_payloads(db)
    second = _write_positions(repo, _new_run(repo))
    (fresh,) = db.rows("source_payloads", "erased_at IS NULL")
    (batch,) = db.rows("source_snapshot_batches", "id = ?", (second.batch_id,))
    assert batch["payload_set_hmac"] == repo._cipher.mac(fresh["content_hmac"])


def test_auth_headers_portal_tokens_and_signed_urls_are_stripped(db, repo, run_id):
    body = _positions_body()
    body["redirectURI"] = f"https://app.example.invalid/c?token={CANARY_SECRETS[0]}"
    body["sessionId"] = CANARY_SECRETS[1]
    body["results"][0]["statement_url"] = SIGNED_URL
    body["results"][0]["Authorization"] = f"Bearer {CANARY_SECRETS[0]}"
    body["results"][1]["note"] = "Signature guarantee required"
    result = _write_positions(repo, run_id, body)
    assert result.stripped_fields == 4
    (page,) = repo.read_payloads(result.batch_id)
    for secret in CANARY_SECRETS:
        assert secret.encode() not in page.plaintext
    stored = json.loads(page.plaintext)
    assert "redirectURI" not in stored and "sessionId" not in stored
    assert stored["results"][0]["statement_url"] == repo_mod.STRIPPED_MARKER
    assert "Authorization" not in stored["results"][0]
    # unrelated text is not mistaken for a secret
    assert stored["results"][1]["note"].startswith("Signature ")


@pytest.mark.parametrize(
    "params",
    [
        {"Authorization": "Bearer x"},
        {"signature": "abc"},
        {"timestamp": "1700000000"},
        {"clientId": "x"},
        {"userSecret": "x"},
        {"next": SIGNED_URL},
        {"nested": {"a": 1}},
    ],
)
def test_request_params_with_secrets_are_refused(db, repo, run_id, params):
    page = Page(
        body=_positions_body(), operation="get_positions", request_params=params
    )
    with pytest.raises(SanitizationError) as err:
        _write_positions(repo, run_id, pages=[page])
    for value in ("Bearer x", "abc", CANARY_SECRETS[2]):
        assert value not in str(err.value)
    assert db.rows("source_snapshot_batches") == []


URL_SECRET = "S3CRET-URL-CANARY"  # noqa: S105  # synthetic canary
SNAPTRADE_SIGNED = (
    "https://api.snaptrade.com/api/v1/accounts?clientId=CID-CANARY"
    f"&timestamp=1&userId=UID-CANARY&userSecret={URL_SECRET}"
)
_SECRET_URLS = [
    SNAPTRADE_SIGNED,
    f"https://app.example.invalid/cb#access_token={URL_SECRET}",
    f"https://app.example.invalid/p;jsessionid={URL_SECRET}",
    f"  https://app.example.invalid/c?token={URL_SECRET}",
    f"\thttps://app.example.invalid/c?page=1&api-key={URL_SECRET}",
    f"HTTPS://APP.EXAMPLE.INVALID/c?Consumer_Key={URL_SECRET}",
    f"https://app.example.invalid/c?user%53ecret={URL_SECRET}",
    f"https://app.example.invalid/c?user%2553ecret={URL_SECRET}",
    f"https://app.example.invalid/c?%20userSecret={URL_SECRET}",
    f"https://app.example.invalid/c?user_id=UID&X-Amz-Security-Token={URL_SECRET}",
    f"//app.example.invalid/c?clientId=C&userSecret={URL_SECRET}",
    f"userSecret={URL_SECRET}&clientId=C",
    # secrets inside a percent-encoded nested URL (once and twice encoded)
    "https://a.invalid/cb?next=https%3A%2F%2Fapi.snaptrade.com%2Fx%3FclientId"
    f"%3DC%26userSecret%3D{URL_SECRET}",
    "https://a.invalid/cb?page=2&next=https%3A%2F%2Fapi.snaptrade.com%2Fx%3F"
    f"clientId%3DC%26userSecret%3D{URL_SECRET}",
    "https%3A%2F%2Fapi.snaptrade.com%2Fx%3FclientId%3DC%26userSecret%3D"
    f"{URL_SECRET}",
    "https%253A%252F%252Fapi.snaptrade.com%252Fx%253FuserSecret%253D" f"{URL_SECRET}",
]


def _encode_times(text: str, times: int) -> str:
    from urllib.parse import quote

    for _ in range(times):
        text = quote(text, safe="")
    return text


_DEEP = _encode_times(
    f"https://api.snaptrade.com/x?clientId=C&userSecret={URL_SECRET}", 6
)
_SECRET_URLS.append(_DEEP)  # encoded beyond the decode depth: fail closed


def test_param_name_still_encoded_after_last_pass_is_denied():
    deep_name = _encode_times("%63lientId", 6)  # %63 = "c"
    assert repo_mod._denied_param(deep_name)
    assert not repo_mod._denied_param(_encode_times("%70age", 2))  # "page"


@pytest.mark.parametrize("url", _SECRET_URLS)
def test_urls_carrying_auth_params_are_stripped(db, repo, run_id, url):
    body = _positions_body()
    body["results"][0]["next_url"] = url
    result = _write_positions(repo, run_id, body)
    assert result.stripped_fields == 1
    (page,) = repo.read_payloads(result.batch_id)
    assert URL_SECRET.encode() not in page.plaintext
    assert b"CID-CANARY" not in page.plaintext
    stored = json.loads(page.plaintext)
    assert stored["results"][0]["next_url"] == repo_mod.STRIPPED_MARKER


@pytest.mark.parametrize("url", _SECRET_URLS)
def test_request_params_with_auth_urls_are_refused(db, repo, run_id, url):
    page = Page(
        body=_positions_body(),
        operation="get_positions",
        request_params={"next": url},
    )
    with pytest.raises(SanitizationError) as err:
        _write_positions(repo, run_id, pages=[page])
    assert URL_SECRET not in str(err.value)
    assert db.rows("source_snapshot_batches") == []


@pytest.mark.parametrize(
    "text",
    [
        "https://docs.example.invalid/positions?page=2&sort=asc#section-1",
        "https://docs.example.invalid/a;version=3",
        "Signature guarantee required",
        "units=10; price=50.10",
    ],
)
def test_urls_without_auth_params_are_kept(db, repo, run_id, text):
    body = _positions_body()
    body["results"][0]["next_url"] = text
    result = _write_positions(repo, run_id, body)
    assert result.stripped_fields == 0
    (page,) = repo.read_payloads(result.batch_id)
    assert json.loads(page.plaintext)["results"][0]["next_url"] == text


def test_operation_must_be_allowlisted_for_the_resource(db, repo, run_id):
    page = Page(body=_positions_body(), operation="get_balances")
    with pytest.raises(SanitizationError):
        _write_positions(repo, run_id, pages=[page])


def test_unsupported_resource_is_refused(repo, run_id):
    with pytest.raises(ValueError):
        repo.write_batch(
            run_id,
            binding_id=BINDING,
            remote_account_id=ACCOUNT,
            resource="orders",
            pages=[Page(body={}, operation="get_orders")],
            completeness=FetchCompleteness(complete=True, expected_pages=1),
            schema_version="s",
            adapter_version="a",
        )


# ---- keys -------------------------------------------------------------------------


def test_key_provider_is_required_and_validated(db):
    policy = StoragePolicy(10**12)
    with pytest.raises(TypeError):
        MirrorRepository(db.connect, None, policy)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MirrorRepository(db.connect, StaticKeys(enc=b"short"), policy)
    with pytest.raises(ValueError):
        MirrorRepository(db.connect, StaticKeys(addr=b"short"), policy)


def test_repository_never_reads_keys_from_env_or_code():
    tree = ast.parse(Path(repo_mod.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("environ", "getenv"), "keys come from the caller"


def test_tampered_ciphertext_fails_integrity(db, repo, run_id):
    import sqlite3

    result = _write_positions(repo, run_id)
    raw = sqlite3.connect(db.path)
    blob = bytearray(
        raw.execute("SELECT ciphertext FROM source_payloads").fetchone()[0]
    )
    blob[-1] ^= 1
    raw.execute("UPDATE source_payloads SET ciphertext = ?", (bytes(blob),))
    raw.commit()
    raw.close()
    with pytest.raises(PayloadIntegrityError):
        repo.rebuild(result.batch_id)


def test_wrong_key_cannot_read_payloads(db, repo, run_id):
    result = _write_positions(repo, run_id)
    other = MirrorRepository(db.connect, StaticKeys(), StoragePolicy(10**12))
    with pytest.raises(PayloadIntegrityError):
        other.rebuild(result.batch_id)


# ---- retention / storage ------------------------------------------------------------


def test_storage_threshold_pauses_sync_with_explicit_error(db, keys, run_id):
    repo = MirrorRepository(
        db.connect, keys, StoragePolicy(capacity_bytes=1000, pause_ratio=Decimal("0.9"))
    )
    db.schema_bytes = 900
    with pytest.raises(StorageThresholdExceeded) as err:
        _write_positions(repo, run_id)
    assert err.value.error_class == "storage_threshold"
    assert db.rows("source_snapshot_batches") == []
    (run,) = db.rows("source_sync_runs")
    assert run["state"] == "paused" and run["error_class"] == "storage_threshold"


def test_storage_threshold_refuses_to_start_a_run(db, keys):
    repo = MirrorRepository(db.connect, keys, StoragePolicy(capacity_bytes=100))
    db.schema_bytes = 100
    with pytest.raises(StorageThresholdExceeded):
        repo.start_sync_run(
            binding_id=BINDING,
            consent_policy_id=POLICY,
            policy_epoch=1,
            requested_by="schedule",
            scope={},
        )
    (run,) = db.rows("source_sync_runs")
    assert run["state"] == "paused"


def test_below_threshold_writes(db, keys, run_id):
    repo = MirrorRepository(db.connect, keys, StoragePolicy(capacity_bytes=1000))
    db.schema_bytes = 899
    assert _write_positions(repo, run_id).success


def test_repository_has_no_delete_statements():
    tree = ast.parse(Path(repo_mod.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = " ".join(node.value.upper().split())
            for verb in ("DELETE FROM", "TRUNCATE ", "DROP ", "REPLACE INTO"):
                assert verb not in text, "the mirror is append-only"


# ---- rebuild (AT-29) ----------------------------------------------------------------


def test_rebuild_reproduces_typed_rows_from_payloads_only(
    db, repo, run_id, monkeypatch
):
    result = _write_positions(repo, run_id)
    stored = db.rows("source_position_snapshots", "batch_id = ?", (result.batch_id,))

    def no_files(*_a, **_k):
        raise AssertionError("rebuild must not read external files")

    monkeypatch.setattr("builtins.open", no_files)
    monkeypatch.setattr(Path, "read_bytes", no_files)
    rebuilt = repo.rebuild(result.batch_id)
    monkeypatch.undo()

    assert rebuilt.matches_stored
    assert (
        rebuilt.content_sha256
        == db.rows("source_snapshot_batches")[0]["content_sha256"]
    )
    assert len(rebuilt.rows) == len(stored)
    want = sorted(
        (r["remote_instrument_id"], r["position_discriminator"], r["units"])
        for r in stored
    )
    got = sorted(
        (
            r["remote_instrument_id"],
            r["position_discriminator"],
            None if r["units"] is None else format(r["units"], "f"),
        )
        for r in rebuilt.rows
    )
    assert got == want
    again = repo.rebuild(result.batch_id)
    assert again.rows == rebuilt.rows  # deterministic


def test_rebuild_into_new_batch_reuses_payloads(db, repo, run_id):
    first = _write_balances(repo, run_id)
    run2 = repo.start_sync_run(
        binding_id=BINDING,
        consent_policy_id=POLICY,
        policy_epoch=1,
        requested_by="owner",
        scope={"rebuild_of": first.batch_id},
    )
    second = repo.rebuild_into_new_batch(first.batch_id, run2)
    assert second.success and second.batch_id != first.batch_id
    assert second.payloads_reused == 1 and second.payloads_new == 0
    batches = {b["id"]: b for b in db.rows("source_snapshot_batches")}
    assert (
        batches[first.batch_id]["content_sha256"]
        == batches[second.batch_id]["content_sha256"]
    )
    assert len(db.rows("source_payloads")) == 1


def test_rebuild_of_quarantined_batch_is_refused(db, repo, run_id):
    body = _positions_body()
    body["results"][1]["units"] = "bad"
    result = _write_positions(repo, run_id, body)
    with pytest.raises(ValueError):
        repo.rebuild_into_new_batch(result.batch_id, run_id)


# ---- target resolution, SQL hygiene, logs ---------------------------------------------


def test_repository_refuses_any_other_schema(tmp_path, keys):
    fmp = FakeMirrorDB(tmp_path / "fmp.sqlite", database="openbb_fmp_cache_test")
    repo = MirrorRepository(fmp.connect, keys, StoragePolicy(10**12))
    with pytest.raises(MirrorTargetError):
        repo.start_sync_run(
            binding_id=BINDING,
            consent_policy_id=POLICY,
            policy_epoch=1,
            requested_by="owner",
            scope={},
        )
    assert [s for s, _ in fmp.statements] == ["SELECT DATABASE()"]
    assert fmp.rows("source_sync_runs") == []


def test_from_env_refuses_a_non_mirror_database(monkeypatch, keys):
    for name, value in {
        "HOST": "127.0.0.1",
        "PORT": "1",
        "USER": "nobody",
        "PASSWORD": "x",
        "NAME": "openbb_fmp_cache_test",
    }.items():
        monkeypatch.setenv(f"PDP_MIRROR_DB_{name}", value)
    with pytest.raises(MirrorTargetError):
        MirrorRepository.from_env(keys, StoragePolicy(10**12))


def test_sql_is_parameterised_no_value_in_statement_text(db, repo, run_id):
    _write_positions(repo, run_id)
    _write_balances(repo, run_id)
    for sql, _ in db.statements:
        for value in (CANARY_SYMBOL, CANARY_AMOUNT, ACCOUNT, BINDING, "1234.50"):
            assert value not in sql


def test_logs_and_errors_carry_no_financial_values(db, repo, run_id, caplog):
    caplog.set_level(logging.DEBUG)
    body = _positions_body()
    body["results"][0]["Authorization"] = f"Bearer {CANARY_SECRETS[0]}"
    _write_positions(repo, run_id, body)
    db.fail_on = "INSERT INTO source_fetch_coverage"
    with pytest.raises(MirrorWriteError) as err:
        _write_positions(repo, run_id, copy.deepcopy(body))
    text = caplog.text + str(err.value) + repr(err.value)
    for value in (CANARY_SYMBOL, CANARY_AMOUNT, ACCOUNT, *CANARY_SECRETS):
        assert value not in text

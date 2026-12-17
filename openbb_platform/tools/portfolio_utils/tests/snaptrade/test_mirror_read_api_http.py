"""HTTP layer + SQL text + settings of the restricted mirror read API (#1561).

Token gate (constant time), binding/owner configured server side, envelope on
every status with ``private_no_model`` and ``no-store``, no payload route, no
upstream bypass, ``PDP_MIRROR_DB_*`` only (no ``DB_*`` fallback), every SQL
statement a binding-scoped SELECT that never touches payloads or financial
tables.
"""

# ruff: noqa: D103, S105, S106
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.snaptrade_cache.read_api import repository as repo_mod
from portfolio_utils.snaptrade_cache.read_api.router import (
    API_PREFIX,
    BINDING_ENV,
    OWNER_ENV,
    REF_KEY_ENV,
    REF_KEY_FILE_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    create_app,
)
from portfolio_utils.snaptrade_cache.read_api.service import MirrorReadService
from portfolio_utils.snaptrade_cache.read_api.settings import (
    MirrorReaderConfigError,
    MirrorReaderSettings,
)

from .mirror_read_fakes import (
    BATCH,
    BINDING,
    OTHER_BATCH,
    OWNER,
    FakeMirrorRepository,
    seeded_store,
)

TOKEN = "synthetic-mirror-token-0001"
REF_KEY = "synthetic-ref-key-0001-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = f"{API_PREFIX}/broker-cache"
PKG = Path(repo_mod.__file__).resolve().parent


@pytest.fixture
def store():
    return seeded_store()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, OWNER)
    monkeypatch.setenv(BINDING_ENV, BINDING)
    monkeypatch.setenv(REF_KEY_ENV, REF_KEY)
    monkeypatch.delenv("PDP_READ_API_TOKEN", raising=False)
    monkeypatch.delenv("PDP_READ_API_TOKEN_FILE", raising=False)
    monkeypatch.delenv(REF_KEY_FILE_ENV, raising=False)
    svc = MirrorReadService(FakeMirrorRepository(store))
    with TestClient(create_app(service=svc)) as c:
        yield c


def _labelled(resp):
    body = resp.json()
    assert body["meta"]["privacy_classification"] == "private_no_model"
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    return body


# ---- HTTP --------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["capabilities", "coverage", "sync-status", f"receipts/{BATCH}"]
)
def test_routes_return_envelope(client, path):
    resp = client.get(f"{BASE}/{path}", headers=AUTH)
    assert resp.status_code == 200
    body = _labelled(resp)
    assert body["meta"]["acceptance"] == "unaccepted"
    assert body["data"]


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}],
)
def test_token_gate(client, headers):
    resp = client.get(f"{BASE}/capabilities", headers=headers)
    assert resp.status_code == 401
    body = _labelled(resp)
    assert body["data"] is None and body["errors"][0]["code"] == "unauthorized"


def test_token_compared_in_constant_time(client, monkeypatch):
    from portfolio_utils.snaptrade_cache.read_api import router

    seen = []
    real = router.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(router.hmac, "compare_digest", spy)
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 200
    assert seen == [(TOKEN.encode(), TOKEN.encode())]
    seen.clear()
    hdr = {"Authorization": "Bearer wrong-token"}
    assert client.get(f"{BASE}/coverage", headers=hdr).status_code == 401
    assert seen == [(b"wrong-token", TOKEN.encode())]


def test_canonical_token_does_not_open_mirror(client, monkeypatch):
    monkeypatch.setenv("PDP_READ_API_TOKEN", "canonical-token")
    hdr = {"Authorization": "Bearer canonical-token"}
    assert client.get(f"{BASE}/capabilities", headers=hdr).status_code == 401


@pytest.mark.parametrize("via_file", [False, True])
def test_shared_canonical_token_refuses_to_serve(
    client, store, monkeypatch, tmp_path, caplog, via_file
):
    if via_file:
        path = tmp_path / "canonical-token"
        path.write_text(f"{TOKEN}\n", encoding="utf-8")
        monkeypatch.setenv("PDP_READ_API_TOKEN_FILE", str(path))
    else:
        monkeypatch.setenv("PDP_READ_API_TOKEN", TOKEN)
    resp = client.get(f"{BASE}/coverage", headers=AUTH)
    assert resp.status_code == 503
    assert _labelled(resp)["errors"][0]["code"] == "not_configured"
    assert store.calls == []
    assert "SharedTokenError" in caplog.text
    assert TOKEN not in caplog.text and TOKEN not in resp.text


def test_shared_token_check_is_constant_time(client, monkeypatch):
    from portfolio_utils.snaptrade_cache.read_api import router

    seen = []
    real = router.hmac.compare_digest
    monkeypatch.setattr(
        router.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or real(a, b)
    )
    monkeypatch.setenv("PDP_READ_API_TOKEN", "a-different-canonical-token")
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 200
    assert (TOKEN.encode(), b"a-different-canonical-token") in seen


def test_distinct_canonical_token_still_serves(client, monkeypatch):
    monkeypatch.setenv("PDP_READ_API_TOKEN", "a-different-canonical-token")
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 200


def test_token_file_wins(client, monkeypatch, tmp_path):
    path = tmp_path / "token"
    path.write_text("from-file-token\n", encoding="utf-8")
    monkeypatch.setenv(TOKEN_FILE_ENV, str(path))
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 401
    hdr = {"Authorization": "Bearer from-file-token"}
    assert client.get(f"{BASE}/coverage", headers=hdr).status_code == 200


@pytest.mark.parametrize("env", [TOKEN_ENV, OWNER_ENV, BINDING_ENV, REF_KEY_ENV])
def test_missing_config_fails_closed_503(client, monkeypatch, env):
    monkeypatch.delenv(env)
    resp = client.get(f"{BASE}/capabilities", headers=AUTH)
    assert resp.status_code == 503
    assert _labelled(resp)["errors"][0]["code"] == "not_configured"


def test_missing_ref_key_fails_closed_before_any_read(client, store, monkeypatch):
    monkeypatch.delenv(REF_KEY_ENV)
    resp = client.get(f"{BASE}/receipts/{BATCH}", headers=AUTH)
    assert resp.status_code == 503
    assert _labelled(resp)["errors"][0]["code"] == "not_configured"
    assert store.calls == []


@pytest.mark.parametrize("value", ["short", " " * 40])
def test_short_ref_key_fails_closed(client, monkeypatch, value):
    monkeypatch.setenv(REF_KEY_ENV, value)
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 503


def test_unreadable_ref_key_file_fails_closed(client, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv(REF_KEY_FILE_ENV, str(tmp_path / "missing"))
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 503


def test_ref_key_file_wins_and_key_never_leaks(client, monkeypatch, tmp_path, caplog):
    path = tmp_path / "refkey"
    path.write_bytes(b"file-ref-key-0001-0123456789abcdef-xyz\n")
    url = f"{BASE}/receipts/{BATCH}"
    env_ref = client.get(url, headers=AUTH).json()["data"]["account_ref"]
    monkeypatch.setenv(REF_KEY_FILE_ENV, str(path))
    resp = client.get(url, headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["data"]["account_ref"] != env_ref
    for secret in (REF_KEY, "file-ref-key-0001"):
        assert secret not in resp.text and secret not in caplog.text


@pytest.mark.parametrize("value", ["not-a-uuid", f"{BINDING},{BINDING}", " "])
def test_malformed_binding_fails_closed(client, monkeypatch, value):
    monkeypatch.setenv(BINDING_ENV, value)
    assert client.get(f"{BASE}/coverage", headers=AUTH).status_code == 503


@pytest.mark.parametrize("rid", [OTHER_BATCH, "nope", "00000000-0000-4000-8000-0"])
def test_receipt_not_found_never_reveals_existence(client, rid):
    resp = client.get(f"{BASE}/receipts/{rid}", headers=AUTH)
    assert resp.status_code == 404
    body = _labelled(resp)
    assert body["errors"][0]["message"] == "not found"
    assert rid not in resp.text


@pytest.mark.parametrize(
    "path",
    [
        f"receipts/{BATCH}/payload",
        "payloads",
        f"payloads/{BATCH}",
        "accounts",
        "positions",
        "balances",
        "transactions",
    ],
)
def test_no_payload_or_financial_routes(client, path):
    resp = client.get(f"{BASE}/{path}", headers=AUTH)
    assert resp.status_code == 404
    assert _labelled(resp)["errors"][0]["code"] == "not_found"


@pytest.mark.parametrize(
    "path", ["receipts/", "receipts/a/b", "receipts/a%2Fb", "nope", "../../x"]
)
def test_framework_errors_are_enveloped_without_auth_detail(client, path):
    resp = client.get(f"{BASE}/{path}")
    assert resp.status_code == 404
    body = _labelled(resp)
    assert body["data"] is None and "detail" not in body


@pytest.mark.parametrize(
    "flag", ["live", "refresh", "provider", "payload", "include_payload", "decrypt"]
)
def test_no_bypass_or_payload_flag(client, store, flag):
    resp = client.get(f"{BASE}/coverage?{flag}=true", headers=AUTH)
    assert resp.status_code == 400
    assert _labelled(resp)["errors"][0]["code"] == "invalid_request"
    assert store.calls == []


def test_bad_query_values_are_enveloped_400(client):
    for q in ("limit=abc", "limit=0", "limit=501", "cursor=%%%", "resource=a;b"):
        resp = client.get(f"{BASE}/coverage?{q}", headers=AUTH)
        assert resp.status_code == 400, q
        _labelled(resp)


def test_db_outage_is_retryable_503(client, store):
    store.unavailable = True
    resp = client.get(f"{BASE}/sync-status", headers=AUTH)
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"
    body = _labelled(resp)
    assert body["cache_state"] == "unavailable"
    assert body["errors"][0]["retryable"] is True


def test_unexpected_error_is_enveloped_500_without_details(client, store, caplog):
    store.coverage[0]["recorded_at"] = "SECRET-DETAIL-123"
    resp = client.get(f"{BASE}/coverage", headers=AUTH)
    assert resp.status_code == 500
    assert "SECRET-DETAIL-123" not in resp.text
    assert "SECRET-DETAIL-123" not in caplog.text
    _labelled(resp)


def test_only_get_is_routed(client):
    for method in ("post", "put", "delete", "patch"):
        resp = getattr(client, method)(f"{BASE}/coverage", headers=AUTH)
        assert resp.status_code == 405
        assert _labelled(resp)["errors"][0]["code"] == "method_not_allowed"


def test_no_docs_or_openapi_exposed(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


# ---- SQL text ----------------------------------------------------------------

_FORBIDDEN_TABLES = (
    "source_payloads",
    "source_payload_observations",
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
    "source_transactions",
    "source_order_observations",
    "source_accounts",
    "source_instruments",
)
_FORBIDDEN_COLUMNS = (
    "ciphertext",
    "content_hmac",
    "payload_set_hmac",
    "content_sha256",
    "scope",
    "request_params",
)


@pytest.mark.parametrize("name", sorted(repo_mod.QUERIES))
def test_every_query_is_binding_scoped_select(name):
    sql = repo_mod.QUERIES[name]
    assert sql.lstrip().upper().startswith("SELECT")
    for word in ("INSERT", "UPDATE", "DELETE", "REPLACE", "INTO", "LOCK"):
        assert not re.search(rf"\b{word}\b", sql.upper()), word
    # every table alias carries the binding predicate
    tables = re.findall(r"\b(?:FROM|JOIN)\s+(\w+)\s+(\w+)", sql)
    assert tables
    for _table, alias in tables:
        assert f"{alias}.binding_id = %s" in sql, (name, alias)
    for table in _FORBIDDEN_TABLES:
        assert not re.search(rf"\b{table}\b", sql), (name, table)
    for col in _FORBIDDEN_COLUMNS:
        assert col not in sql.replace("payload_set_hmac IS NOT NULL", ""), (
            name,
            col,
        )


def test_package_never_names_payload_tables_or_decrypts():
    for path in PKG.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "source_payloads" not in text, path.name
        assert "AESGCM" not in text and "decrypt(" not in text, path.name


def test_package_imports_no_adapter_or_network_client():
    banned = (
        "portfolio_utils.snaptrade",
        "requests",
        "httpx",
        "urllib.request",
        "aiohttp",
        "snaptrade_client",
        "socket",
    )
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue  # relative imports stay inside snaptrade_cache
                names = [node.module or ""]
            for name in names:
                for bad in banned:
                    assert not (
                        name == bad or name.startswith(bad + ".")
                    ), f"{path.name}: {name}"


# ---- settings ----------------------------------------------------------------

_GOOD = {
    "PDP_MIRROR_DB_HOST": "127.0.0.1",
    "PDP_MIRROR_DB_PORT": "34015",
    "PDP_MIRROR_DB_USER": "mirror_reader",
    "PDP_MIRROR_DB_PASSWORD": "x",
    "PDP_MIRROR_DB_NAME": "openbb_snaptrade_cache",
}


def test_settings_read_mirror_prefix_only():
    cfg = MirrorReaderSettings.from_env(_GOOD)
    assert cfg.database == "openbb_snaptrade_cache" and cfg.port == 34015
    assert "x" not in repr(cfg).replace("mirror_reader", "")


def test_settings_no_db_fallback():
    env = {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "3306",
        "DB_USER": "u",
        "DB_PASSWORD": "p",
        "DB_NAME": "openbb_snaptrade_cache",
        "MYSQL_HOST": "127.0.0.1",
        "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
    }
    with pytest.raises(MirrorReaderConfigError) as info:
        MirrorReaderSettings.from_env(env)
    assert "PDP_MIRROR_DB_HOST" in str(info.value)


@pytest.mark.parametrize(
    "name",
    ["openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_portfolio", "mysql", ""],
)
def test_settings_refuse_other_schemas(name):
    with pytest.raises(MirrorReaderConfigError):
        MirrorReaderSettings.from_env({**_GOOD, "PDP_MIRROR_DB_NAME": name})


def test_settings_accept_throwaway_schema():
    env = {**_GOOD, "PDP_MIRROR_DB_NAME": "pdp_smoke_m_abc123"}
    assert MirrorReaderSettings.from_env(env).database == "pdp_smoke_m_abc123"


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_settings_bad_port(port):
    with pytest.raises(MirrorReaderConfigError):
        MirrorReaderSettings.from_env({**_GOOD, "PDP_MIRROR_DB_PORT": port})

"""Transport hardening: verified TLS, pinned host, no proxy, no redirects."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

import io
import ssl
import traceback
import urllib.error
import urllib.request

import pytest
from portfolio_utils.snaptrade import (
    OFFICIAL_BASE_URL,
    RedirectRefused,
    SnapTradeHTTPError,
    TransportError,
    TransportResponse,
    UrllibTransport,
)

from .adapter_support import ACCOUNT_ID, make_client, ok_json


def test_official_base_url_is_pinned() -> None:
    assert OFFICIAL_BASE_URL == "https://api.snaptrade.com"


def test_client_has_no_base_url_override() -> None:
    with pytest.raises(TypeError):
        make_client(base_url="https://evil.example")


def test_tls_context_verifies_certificates_and_hostnames() -> None:
    ctx = UrllibTransport()._ssl_context
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_insecure_context_is_rejected() -> None:
    ctx = ssl._create_unverified_context()  # noqa: S323  (must be refused)
    with pytest.raises(ValueError):
        UrllibTransport(ssl_context=ctx)


def test_opener_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    handlers = UrllibTransport()._opener.handlers
    proxies = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert all(h.proxies == {} for h in proxies)
    assert not [h for h in handlers if any(m.endswith("proxy_open") for m in dir(h))]


def test_opener_has_only_https_and_no_redirect_or_file_handlers() -> None:
    handlers = UrllibTransport()._opener.handlers
    kinds = {type(h) for h in handlers}
    assert urllib.request.HTTPHandler not in kinds
    assert urllib.request.FileHandler not in kinds
    assert urllib.request.FTPHandler not in kinds
    assert urllib.request.DataHandler not in kinds
    assert urllib.request.HTTPRedirectHandler not in kinds
    https = [h for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https) == 1


def test_redirect_handler_never_follows() -> None:
    handlers = UrllibTransport()._opener.handlers
    redirect = [h for h in handlers if hasattr(h, "redirect_request")]
    assert redirect, "a refusing redirect handler must be installed"
    for handler in redirect:
        req = urllib.request.Request("https://api.snaptrade.com/accounts")
        assert (
            handler.redirect_request(  # type: ignore[attr-defined]
                req, None, 302, "Found", {}, "https://evil.example/x"
            )
            is None
        )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_client_refuses_redirect_responses(status: int) -> None:
    client, transport = make_client()
    transport.responses.append(
        TransportResponse(
            status=status,
            headers={"Location": "https://evil.example/steal"},
            body=b"",
        )
    )
    with pytest.raises(RedirectRefused) as err:
        client.get_positions(ACCOUNT_ID)
    assert len(transport.calls) == 1
    assert "evil.example" not in str(err.value)


@pytest.mark.parametrize(
    "status,category",
    [
        (400, "bad_request"),
        (401, "auth"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "upstream"),
        (503, "upstream"),
    ],
)
def test_http_errors_carry_category_only(status: int, category: str) -> None:
    client, transport = make_client()
    transport.responses.append(
        ok_json({"detail": "CANARY-ACCT-0000-9999", "status_code": status}, status)
    )
    with pytest.raises(SnapTradeHTTPError) as err:
        client.list_accounts()
    assert err.value.status == status and err.value.category == category
    assert "CANARY" not in str(err.value) and "CANARY" not in repr(err.value)


def test_retry_after_is_exposed_for_fs008() -> None:
    client, transport = make_client()
    transport.responses.append(ok_json({}, 429, **{"Retry-After": "7"}))
    with pytest.raises(SnapTradeHTTPError) as err:
        client.list_accounts()
    assert err.value.retry_after == 7


def test_json_numbers_decode_as_decimal_not_float() -> None:
    client, transport = make_client()
    transport.responses.append(
        TransportResponse(200, {}, b'{"amount": 987654.321, "n": 3}')
    )
    result = client.list_accounts()
    assert str(result.data["amount"]) == "987654.321"
    assert type(result.data["amount"]).__name__ == "Decimal"
    assert result.data["n"] == 3


def test_invalid_json_is_a_safe_error() -> None:
    client, transport = make_client()
    transport.responses.append(TransportResponse(200, {}, b"<html>CANARY</html>"))
    with pytest.raises(Exception) as err:
        client.list_accounts()
    assert "CANARY" not in str(err.value)


def test_default_transport_failure_has_no_url_or_context() -> None:
    transport = UrllibTransport()
    url = (
        "https://api.snaptrade.com/accounts?clientId=CANARY-CLIENT-ID-0000&timestamp=1"
    )

    def boom(*_a: object, **_k: object) -> None:
        raise urllib.error.URLError(f"failed {url} CANARY-SIGNATURE-0000")

    transport._opener.open = boom  # type: ignore[method-assign]
    headers = {"Signature": "CANARY-SIGNATURE-0000"}
    with pytest.raises(TransportError) as err:
        transport.send("GET", url, headers, None, 5)
    exc = err.value
    assert exc.__cause__ is None and exc.__context__ is None
    text = str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
    assert "CANARY" not in text and "api.snaptrade.com/" not in text


def test_default_transport_returns_http_errors_as_responses() -> None:
    transport = UrllibTransport()
    url = "https://api.snaptrade.com/accounts"

    def http_error(*_a: object, **_k: object) -> None:
        raise urllib.error.HTTPError(
            url, 302, "Found", {"Location": "https://evil.example"}, io.BytesIO(b"")
        )

    transport._opener.open = http_error  # type: ignore[method-assign]
    resp = transport.send("GET", url, {}, None, 5)
    assert resp.status == 302 and resp.headers["Location"] == "https://evil.example"

"""Same-origin owner console (#1612): page, CSP, owner gate, masking, no GET effects.

Synthetic values only; reuses the #1566 in-memory harness (no broker, no DB).
"""

# ruff: noqa: D103, F811

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    connector_panel as cp,
    owner_auth,
    owner_console as oc,
)

from .test_connector_panel_1566 import (  # noqa: F401  (h is a pytest fixture)
    AUTH,
    NOW,
    OWNER,
    OWNER_SECRET,
    Harness,
    _rec,
    h,
)

ASSETS = (oc.CONSOLE_PATH, oc.SCRIPT_PATH, oc.STYLE_PATH)


def _mutation_state(h: Harness) -> tuple:
    return (
        h.control_repo.current_epoch(OWNER),
        tuple(
            h.engine.link_state(OWNER, r.source_key)
            for r in h.engine.discoveries(OWNER)
        ),
        tuple(h.sources.mirror.calls),
        dict(h.sources.pending),
    )


@pytest.mark.parametrize("path", ASSETS)
def test_get_is_open_constant_and_has_no_side_effects(h: Harness, path) -> None:
    before = _mutation_state(h)
    first = h.client.get(path)  # no bearer: a browser navigation has none
    second = h.client.get(path)
    assert first.status_code == 200 and first.text == second.text
    assert _mutation_state(h) == before
    assert not first.headers.get("set-cookie")


def test_console_embeds_no_account_data(h: Harness) -> None:
    body = h.client.get(oc.CONSOLE_PATH).text + h.client.get(oc.SCRIPT_PATH).text
    for canary in ("rem-acct-canary", OWNER, OWNER_SECRET):
        assert canary not in body


@pytest.mark.parametrize("path", ASSETS)
def test_strict_csp_and_hardening_headers(h: Harness, path) -> None:
    res = h.client.get(path)
    csp = res.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "form-action 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert "http:" not in csp and "*" not in csp
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert res.headers["cross-origin-opener-policy"] == "same-origin"
    assert res.headers["cross-origin-resource-policy"] == "same-origin"


def test_secret_fields_opt_out_of_password_manager_storage(h: Harness) -> None:
    html = h.client.get(oc.CONSOLE_PATH).text
    assert html.count('autocomplete="new-password"') == 2
    assert 'type="password" autocomplete="off"' not in html


def test_page_has_no_inline_script_handlers_or_external_urls(h: Harness) -> None:
    html = h.client.get(oc.CONSOLE_PATH).text
    for block in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        assert 'src="console/console.js"' in block[0] and not block[1].strip()
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert "<style" not in html and "style=" not in html
    assert "<form" in html and "action=" not in html  # JS-handled, CSP-blocked
    assert not re.search(r"(?:src|href)=\"(?:https?:)?//", html)


def test_script_is_safe_keyboard_native_and_same_origin(h: Harness) -> None:
    js = h.client.get(oc.SCRIPT_PATH).text
    for banned in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "eval(",
        "new Function",
        "document.write",
        "localStorage",
        "sessionStorage",
        "document.cookie",
        "http://",
        "https://",
    ):
        assert banned not in js, banned
    assert (
        "household_id" in js
        and "X-CSRF-Token" in js
        and 'credentials: "same-origin"' in js
    )
    assert "textContent" in js
    # actions are native buttons (Tab/Enter/Space), not click-only elements
    assert 'createElement("button")' in js and 'b.type = "button"' in js


# -- the routes the console calls keep their owner gate ----------------------


def test_data_routes_still_need_the_widget_token(h: Harness) -> None:
    assert h.client.get(cp.ACCOUNTS_PATH).status_code == 401
    res = h.client.post(
        cp.DECISION_PATH.format(account_ref=h.ref()), json={"action": "exclude"}
    )
    assert res.status_code == 401


def test_decision_refused_without_owner_session(h: Harness) -> None:
    before = _mutation_state(h)
    res = h.client.post(
        cp.DECISION_PATH.format(account_ref=h.ref()),
        json={"action": "include_new"},
        headers=AUTH,
    )
    assert res.status_code in (401, 403)
    assert _mutation_state(h) == before


def test_decision_refused_without_or_with_forged_csrf(h: Harness) -> None:
    owner = h.login()
    before = _mutation_state(h)
    path = cp.DECISION_PATH.format(account_ref=h.ref())
    no_csrf = {k: v for k, v in owner.items() if k != owner_auth.CSRF_HEADER}
    for headers in (no_csrf, {**owner, owner_auth.CSRF_HEADER: "forged"}):
        res = h.client.post(
            path,
            json={"action": "include_new", "household_id": "hh-1"},
            headers=headers,
        )
        assert res.status_code in (401, 403)
    assert _mutation_state(h) == before


def test_console_flow_login_list_accept_exclude(h: Harness) -> None:
    """Exactly what console.js does: session, list, decide with the CSRF header."""
    login = h.client.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    # The cookie is Secure and the test transport is http: send it as a browser
    # on https would.
    cookie = login.headers["set-cookie"].split(";", 1)[0]
    h.client.cookies.clear()
    rows = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    ref = rows[0]["account_ref"]
    path = cp.DECISION_PATH.format(account_ref=ref)
    headers = {**AUTH, owner_auth.CSRF_HEADER: csrf, "Cookie": cookie}
    first = h.client.post(
        path, json={"action": "include_new", "household_id": "hh-1"}, headers=headers
    )
    assert first.status_code == 200, first.text
    # the double epoch bump of #1566 still brackets the decision
    assert first.json()["policy_epoch"] >= 2
    after = {
        r["account_ref"]: r for r in h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    }
    assert after[ref]["state"] == "included"
    second = h.client.post(path, json={"action": "exclude"}, headers=headers)
    assert second.status_code == 200
    again = {
        r["account_ref"]: r for r in h.client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()
    }
    assert again[ref]["state"] == "excluded"


# -- masking -----------------------------------------------------------------


def test_listed_labels_are_masked_and_carry_no_canaries(h: Harness) -> None:
    h.engine.discover(
        OWNER,
        [_rec("rem-acct-canary-9999", "Z123456789", institution_name="Bank 123456789")],
        now=NOW,
    )
    res = h.client.get(cp.ACCOUNTS_PATH, headers=AUTH)
    assert res.status_code == 200
    for row in res.json():
        assert not re.search(r"\d{5,}", row["account"]), row["account"]
    assert "123456789" not in res.text and "rem-acct-canary" not in res.text
    # the console renders only these fields, never the provider handle
    js = h.client.get(oc.SCRIPT_PATH).text
    shown = set(re.findall(r"cell\(tr, row\.(\w+)\)", js))
    assert shown <= {
        "account",
        "state",
        "review",
        "suggested_account",
        "coverage",
        "decision_status",
    }


def _browser(h: Harness) -> TestClient:
    """Return a client on https with a real cookie jar, like a browser."""
    return TestClient(h.client.app, base_url="https://testserver")


def _real_login_and_decide(h: Harness):
    client = _browser(h)
    login = client.post("/owner/session", json={"secret": OWNER_SECRET}, headers=AUTH)
    assert login.status_code == 200
    ref = client.get(cp.ACCOUNTS_PATH, headers=AUTH).json()[0]["account_ref"]
    return client.post(
        cp.DECISION_PATH.format(account_ref=ref),
        json={"action": "include_new", "household_id": "hh-1"},
        headers={**AUTH, owner_auth.CSRF_HEADER: login.json()["csrf_token"]},
    )


def test_real_login_cookie_reaches_the_decision_route(h: Harness, monkeypatch) -> None:
    monkeypatch.setenv(owner_auth.COOKIE_PATH_ENV, "/")
    assert _real_login_and_decide(h).status_code == 200


def test_default_cookie_path_is_gateway_scoped_direct_port_is_refused(
    h: Harness, monkeypatch
) -> None:
    """Default /import cookie path: direct (unprefixed) calls get no cookie."""
    monkeypatch.delenv(owner_auth.COOKIE_PATH_ENV, raising=False)
    assert _real_login_and_decide(h).status_code == 403

"""Owner controls follow-ups (#1716): account picker, logout failure, trailing slash.

* ``GET /owner/pointer-rollback/accounts`` lists the session owner's accounts
  (masked label plus id) behind the bearer token, the owner session and its
  CSRF token; the store reads only ``accounts.id/owner_id/masked_label`` of
  that owner, and the page uses it as the rollback account picker.
* Logout: ``/owner/session/end`` forgets the session server side (the same
  cookie and CSRF token are refused afterwards); the page shows a refused or
  failed sign-out instead of clearing itself.
* ``/owner/controls/`` redirects to ``../controls`` (constant, no data); every
  other trailing-slash form still meets the token gate.

Synthetic ids, labels and canaries only; the stores are in-memory fakes.
"""

# ruff: noqa: D101, D102, D103, S101, S603, S607
# pylint: disable=redefined-outer-name

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import (
    app as wizard_app,
    owner_auth,
    owner_console as oc,
    owner_controls as ctl,
    pointer_rollback_routes as prr,
)
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    migrate_pointer_rollback as mr,
)
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr

TOKEN = "synthetic-widget-token-1716"  # noqa: S105  # nosec B105
OWNER_SECRET = "synthetic-owner-secret-canary-1716-abcdef"  # noqa: S105  # nosec B105
OWNER = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
ACCT_A = str(uuid.UUID(int=0xA11CE))
ACCT_B = str(uuid.UUID(int=0xB0B))
ACCT_X = str(uuid.UUID(int=0xBAD))  # another owner's account
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
ACCOUNTS_PATH = prr.ACCOUNTS_PATH
NODE = shutil.which("node")


class Store:
    """In-memory rollback store over the real :func:`pr.list_accounts`."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail = False
        self.conn = AccountsConn(
            [
                (OWNER, ACCT_B, "Roth IRA ****0002"),
                (OWNER, ACCT_A, "Brokerage ****0001"),
                # a stored label that is not masked: the route masks it again
                (OWNER, str(uuid.UUID(int=0xC0C)), "Joint 12345678"),
                (OTHER, ACCT_X, "Other owner ****9999"),
            ]
        )

    def list(self, owner_id, account_id, resource):
        self.calls.append(("list", owner_id, account_id, resource))
        return {"account_id": account_id, "rolled_back": False, "generations": []}

    def rollback(self, req, *, apply):
        self.calls.append(("rollback", req.owner_id, apply))
        return pr.RollbackResult(apply, "d" * 8, "a" * 64, ACCT_A, 2, ACCT_B, 1, "csv")

    def accounts(self, owner_id):
        if self.fail:
            raise RuntimeError("db down")
        self.calls.append(("accounts", owner_id))
        return pr.list_accounts(self.conn, owner_id)


class AccountsCursor:
    def __init__(self, conn: AccountsConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        assert sql == pr.SQL_LIST_ACCOUNTS, sql
        self.conn.executed.append((sql, params))
        (owner,) = params
        rows = [(a, label) for o, a, label in self.conn.rows if o == owner]
        self._rows = sorted(rows, key=lambda r: (r[1], r[0]))

    def fetchall(self):
        return list(self._rows)


class AccountsConn:
    def __init__(self, rows) -> None:
        self.rows = rows
        self.executed: list[tuple] = []

    def cursor(self):
        return AccountsCursor(self)


class H:
    def __init__(self, client, store) -> None:
        self.client = client
        self.store = store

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


def _app(tmp_path: Path, store):
    ev = EvidenceStore(tmp_path / "ev")
    ev.ensure()
    wizard = Wizard(ev, sandbox_target(str(tmp_path / "ev" / "s.sqlite")))
    control = cc.ConnectorControl(cc.InMemoryControlRepository(), cc.InMemoryJobQueue())
    return create_app(wizard, control=control, rollbacks=store, clock=lambda: NOW)


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> H:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setenv(owner_auth.SECRET_ENV, OWNER_SECRET)
    monkeypatch.delenv(owner_auth.SECRET_FILE_ENV, raising=False)
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OWNER)
    monkeypatch.delenv(f"{pr.ENV_PREFIX}USER", raising=False)
    store = Store()
    return H(TestClient(_app(tmp_path, store)), store)


# ---- 1. account picker route -------------------------------------------------


def test_accounts_need_token_session_and_csrf(h):
    assert h.client.get(ACCOUNTS_PATH).status_code == 401
    assert h.client.get(ACCOUNTS_PATH, headers=AUTH).status_code == 403
    headers = h.login()
    bogus = {**headers, "Cookie": f"{owner_auth.COOKIE_NAME}=not-a-session"}
    assert h.client.get(ACCOUNTS_PATH, headers=bogus).status_code == 403
    no_csrf = {k: v for k, v in headers.items() if k != owner_auth.CSRF_HEADER}
    assert h.client.get(ACCOUNTS_PATH, headers=no_csrf).status_code == 403
    wrong = {**headers, owner_auth.CSRF_HEADER: "wrong-csrf"}
    assert h.client.get(ACCOUNTS_PATH, headers=wrong).status_code == 403
    no_bearer = {k: v for k, v in headers.items() if k != "Authorization"}
    assert h.client.get(ACCOUNTS_PATH, headers=no_bearer).status_code == 401
    assert h.store.calls == []
    assert h.client.get(ACCOUNTS_PATH, headers=headers).status_code == 200


def test_accounts_list_only_the_session_owners_masked_labels(h):
    res = h.client.get(ACCOUNTS_PATH, headers=h.login())
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "no-store"
    out = res.json()
    assert out == {
        "accounts": [
            {"account_id": ACCT_A, "label": "Brokerage ****0001"},
            {"account_id": str(uuid.UUID(int=0xC0C)), "label": "Joint ****5678"},
            {"account_id": ACCT_B, "label": "Roth IRA ****0002"},
        ]
    }
    assert h.store.calls == [("accounts", OWNER)]
    # owner-scoped SQL: the session owner is the only parameter
    ((sql, params),) = h.store.conn.executed
    assert params == (OWNER,)
    assert "WHERE a.owner_id = %s" in sql
    assert ACCT_X not in res.text and "9999" not in res.text
    assert "12345678" not in res.text


def test_accounts_session_must_belong_to_the_configured_owner(h, monkeypatch):
    headers = h.login()
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, OTHER)
    assert h.client.get(ACCOUNTS_PATH, headers=headers).status_code == 403
    assert h.store.calls == []


def test_accounts_store_unconfigured_or_failing(tmp_path, h):
    h.store.fail = True
    assert h.client.get(ACCOUNTS_PATH, headers=h.login()).status_code == 503
    bare = H(TestClient(_app(tmp_path / "b", None)), None)
    assert bare.client.get(ACCOUNTS_PATH, headers=AUTH).status_code == 403
    assert bare.client.get(ACCOUNTS_PATH, headers=bare.login()).status_code == 503


def test_list_accounts_refuses_a_bad_owner_id_before_sql():
    conn = AccountsConn([])
    with pytest.raises(pr.RollbackRefused) as exc:
        pr.list_accounts(conn, "not-a-uuid")
    assert exc.value.code == "invalid_id"
    assert conn.executed == []


def test_accounts_sql_reads_only_ids_and_masked_labels():
    sql = pr.SQL_LIST_ACCOUNTS
    assert sql.startswith("SELECT a.id, a.masked_label FROM accounts a ")
    for col in ("legacy_label", "account_number", "institution", "amount"):
        assert col not in sql
    assert "LIMIT" in sql


def test_rollback_role_may_read_only_account_ids_and_masked_labels():
    assert mr.READ_COLUMNS["accounts"] == ("id", "owner_id", "masked_label")
    assert (
        "GRANT SELECT (id, owner_id, masked_label) ON openbb_portfolio.accounts "
        f"TO '{mr.ROLE}';" in mr.table_grants_sql()
    )


def test_page_calls_the_accounts_route(h):
    assert ("GET", ACCOUNTS_PATH) in ctl.CALLED_ROUTES
    routes = {
        (m, r.path) for r in h.client.app.routes for m in getattr(r, "methods", ())
    }
    assert ("GET", ACCOUNTS_PATH) in routes
    assert ACCOUNTS_PATH not in wizard_app.OPEN_PATHS


# ---- 2. logout really ends the session ---------------------------------------


def test_token_used_after_logout_is_refused(h):
    headers = h.login()
    assert h.client.get(ACCOUNTS_PATH, headers=headers).status_code == 200
    end = h.client.post("/owner/session/end", headers=headers)
    assert end.status_code == 200
    h.client.cookies.clear()
    # the same cookie and CSRF token replayed after logout: refused everywhere
    assert h.client.get(ACCOUNTS_PATH, headers=headers).status_code == 403
    q = f"{prr.PATH}?account_id={ACCT_A}&resource=positions"
    assert h.client.get(q, headers=headers).status_code == 403
    body = {
        "account_id": ACCT_A,
        "resource": "positions",
        "to_generation_id": ACCT_B,
        "expected_current_generation_id": str(uuid.UUID(int=0xC0C)),
        "reason": "synthetic",
    }
    assert h.client.post(prr.PATH, json=body, headers=headers).status_code == 403
    assert h.client.post("/owner/session/end", headers=headers).status_code == 403
    assert [c[0] for c in h.store.calls] == ["accounts"]


# ---- 3. trailing slash ---------------------------------------------------------


def test_trailing_slash_page_redirects_to_the_page_without_data(h):
    res = h.client.get(ctl.PAGE_PATH + "/", follow_redirects=False)
    assert res.status_code == 308
    # relative, so the gateway mount (/import/owner/controls/) keeps its prefix
    assert res.headers["location"] == "../controls"
    assert not res.content and not res.headers.get("set-cookie")
    for name, value in oc.SECURITY_HEADERS.items():
        assert res.headers[name.lower()] == value, name
    page = h.client.get(ctl.PAGE_PATH + "/")
    assert page.status_code == 200 and page.text == ctl.PAGE
    assert str(page.url).endswith(ctl.PAGE_PATH)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ACCOUNTS_PATH),
        ("GET", ACCOUNTS_PATH + "/"),
        ("GET", prr.PATH),
        ("GET", prr.PATH + "/"),
        ("POST", prr.PATH + "/"),
        ("POST", "/owner/session/end/"),
        ("GET", ctl.LINK_PATH + "/"),
        ("GET", ctl.PAGE_PATH + "//"),
        ("GET", ctl.SCRIPT_PATH + "/"),
        ("GET", "/owner/controls/anything"),
    ],
)
def test_other_slash_forms_still_meet_the_token_gate(h, method, path):
    res = h.client.request(method, path, follow_redirects=False)
    assert res.status_code == 401, (method, path, res.status_code)
    assert h.store.calls == []


def test_only_the_exact_slash_form_is_open():
    extra = ctl.SHELL_PATHS - {ctl.PAGE_PATH, ctl.SCRIPT_PATH, ctl.STYLE_PATH}
    assert extra == {ctl.PAGE_PATH + "/"}


# ---- page behaviour under node -------------------------------------------------

HARNESS = r"""
const vm = require("node:vm");
const fs = require("node:fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const endStatus = Number(process.argv[3]);

class El {
  constructor(tag, id) {
    this.tag = tag; this.id = id || ""; this.children = []; this.attrs = {};
    this.listeners = {}; this.dataset = {}; this.hidden = false; this.value = "";
    this.disabled = false; this._text = "";
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  fire(t) { (this.listeners[t] || []).forEach((f) => f({ preventDefault() {} })); }
  click() { if (!this.disabled) this.fire("click"); }
  focus() {}
}
const ids = {};
const byId = (i) => (ids[i] = ids[i] || new El("x", i));
const document = { getElementById: byId, createElement: (t) => new El(t) };
const text = (n) => n._text + n.children.map(text).join(" ");
const allText = () => Object.values(ids).map(text).join(" ");

const ACCT_A = "00000000-0000-0000-0000-0000000a11ce";
const ACCT_B = "00000000-0000-0000-0000-000000000b0b";
const calls = [];
function reply(url, opts) {
  if (url.endsWith("owner/session")) return [200, { csrf_token: "csrf-synthetic" }];
  if (url.endsWith("owner/session/end")) return endStatus === 0 ? null
    : [endStatus, endStatus === 200 ? { message: "owner session closed" }
       : { detail: { message: "owner session and CSRF token required" } }];
  if (url.endsWith("owner/pointer-rollback/accounts")) return [200, { accounts: [
      { account_id: ACCT_A, label: "Brokerage ****0001",
        account_number: "Z99887766-canary" },
      { account_id: ACCT_B, label: "Roth IRA ****0002" },
      { account_id: "not-a-uuid-canary", label: "bad row" },
      { account_id: ACCT_B, label: 7 }] }];
  if (url.includes("owner/pointer-rollback")) return [200, { account_id: ACCT_B,
      resource: "positions", effective_generation_id: "", generations: [] }];
  return [200, {}];
}
function fakeFetch(url, opts) {
  calls.push({ url, method: opts.method, headers: opts.headers });
  const r = reply(url, opts);
  if (r === null) return Promise.reject(new Error("network down"));
  return Promise.resolve({ ok: r[0] < 300, status: r[0], json: async () => r[1] });
}
class AC { constructor() { this.signal = {}; } abort() {} }
const ctx = vm.createContext({ document, fetch: fakeFetch, setTimeout: () => 0,
  clearTimeout: () => {}, AbortController: AC, encodeURIComponent, Object, JSON,
  String, Array, RegExp, Promise, Math, Error });
vm.runInContext(src, ctx);
const tick = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };

(async () => {
  const out = {};
  byId("token").value = "t"; byId("secret").value = "s";
  byId("login-form").fire("submit");
  await tick();
  const acc = calls.filter((c) => c.url.includes("pointer-rollback/accounts"));
  out.accountCalls = acc.map((c) => ({ url: c.url, method: c.method,
    csrf: c.headers["X-CSRF-Token"] || null }));
  const opts = byId("rb-account").children;
  out.options = opts.map((o) => ({ value: o.value, text: o.textContent }));
  byId("rb-account").value = ACCT_B; byId("rb-account").fire("change");
  byId("rb-resource").value = "positions";
  byId("rb-load").click(); await tick();
  out.chainUrls = calls.filter((c) => c.method === "GET"
    && c.url.includes("pointer-rollback?")).map((c) => c.url);
  out.pickerText = text(byId("rb-account"));

  byId("logout").click(); await tick();
  out.afterLogout = { controlsHidden: byId("controls").hidden,
    loginHidden: byId("login").hidden, status: byId("status").textContent,
    options: byId("rb-account").children.length };
  out.allText = allText();
  process.stdout.write(JSON.stringify(out));
})();
"""


def _run_page(tmp_path: Path, end_status: int) -> dict:
    if NODE is None:
        msg = "node is required for the behavioural owner-controls tests"
        if os.environ.get("CI") or os.environ.get("PDP_REQUIRE_NODE"):
            pytest.fail(msg)
        pytest.skip(msg)
    (tmp_path / "controls.js").write_text(ctl.SCRIPT, encoding="utf-8")
    (tmp_path / "harness.js").write_text(HARNESS, encoding="utf-8")
    res = subprocess.run(  # nosec B603
        [
            NODE,
            str(tmp_path / "harness.js"),
            str(tmp_path / "controls.js"),
            str(end_status),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_picker_lists_masked_labels_from_the_owner_route(tmp_path):
    run = _run_page(tmp_path, 200)
    assert run["accountCalls"] == [
        {
            "url": "../owner/pointer-rollback/accounts",
            "method": "GET",
            "csrf": "csrf-synthetic",
        }
    ]
    a = "00000000-0000-0000-0000-0000000a11ce"
    b = "00000000-0000-0000-0000-000000000b0b"
    assert run["options"] == [
        {"value": "", "text": "Choose an account"},
        {"value": a, "text": f"Brokerage ****0001 ({a})"},
        {"value": b, "text": f"Roth IRA ****0002 ({b})"},
    ]
    assert run["chainUrls"] == [
        f"../owner/pointer-rollback?account_id={b}&resource=positions"
    ]
    for hidden in ("Z99887766-canary", "not-a-uuid-canary", "bad row"):
        assert hidden not in run["allText"], hidden


def test_successful_logout_clears_the_page(tmp_path):
    out = _run_page(tmp_path, 200)["afterLogout"]
    assert out["controlsHidden"] is True and out["loginHidden"] is False
    assert out["status"] == "Signed out."
    assert out["options"] == 1  # only the placeholder is left


@pytest.mark.parametrize("status", [403, 503, 0])
def test_refused_or_failed_logout_is_shown_and_the_page_stays(tmp_path, status):
    out = _run_page(tmp_path, status)["afterLogout"]
    assert out["controlsHidden"] is False and out["loginHidden"] is True
    assert out["status"].startswith("Sign out failed")
    assert "may still be active" in out["status"]
    if status:
        assert f"({status})" in out["status"]

"""Owner controls page (#1694): consent, pause/resume, disconnect, erasure, rollback.

A same-origin page like the #1612 console that calls the *existing* owner
routes with the owner session and its CSRF token. Two layers, no browser:

* static checks on the served shell (open, constant, hardened, no inline
  code, native labelled controls) and on the Workspace link widget;
* behavioural checks that run the served ``controls.js`` under Node with a
  small fake DOM and a fake ``fetch`` (skipped without ``node`` unless
  CI/PDP_REQUIRE_NODE is set). Synthetic values and canaries only.
"""

# ruff: noqa: D103, F811, S603, S607

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest
from portfolio_utils.import_wizard import (
    app as wizard_app,
    owner_console as oc,
    owner_controls as ctl,
)
from portfolio_utils.import_wizard.widgets import widgets_manifest

from .test_connector_panel_1566 import (  # noqa: F401  (h is a pytest fixture)
    AUTH,
    OWNER,
    OWNER_SECRET,
    Harness,
    h,
)

ASSETS = (ctl.PAGE_PATH, ctl.SCRIPT_PATH, ctl.STYLE_PATH)
NODE = shutil.which("node")


# ---- the shell: open, constant, hardened ----------------------------------


@pytest.mark.parametrize("path", ASSETS)
def test_shell_is_open_constant_and_sets_no_cookie(h: Harness, path) -> None:
    epoch = h.control_repo.current_epoch(OWNER)
    first = h.client.get(path)  # no bearer: a browser navigation has none
    assert first.status_code == 200 and first.text == h.client.get(path).text
    assert not first.headers.get("set-cookie")
    assert h.control_repo.current_epoch(OWNER) == epoch


@pytest.mark.parametrize("path", ASSETS)
def test_shell_has_the_console_hardening_headers(h: Harness, path) -> None:
    res = h.client.get(path)
    for name, value in oc.SECURITY_HEADERS.items():
        assert res.headers[name.lower()] == value, name


def test_only_the_shell_is_open_the_link_widget_needs_the_token(h: Harness) -> None:
    assert set(ASSETS) <= wizard_app.OPEN_PATHS
    assert ctl.LINK_PATH not in wizard_app.OPEN_PATHS
    assert h.client.get(ctl.LINK_PATH).status_code == 403
    res = h.client.get(ctl.LINK_PATH, headers=AUTH)
    assert res.status_code == 200
    assert "owner/controls" in res.text


def test_shell_embeds_no_owner_data(h: Harness) -> None:
    body = "".join(h.client.get(p).text for p in ASSETS)
    body += h.client.get(ctl.LINK_PATH, headers=AUTH).text
    for canary in (OWNER, OWNER_SECRET, "rem-acct-canary"):
        assert canary not in body


def test_page_has_no_inline_code_or_external_urls() -> None:
    html = ctl.PAGE
    for attrs, inner in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        assert 'src="controls/controls.js"' in attrs and not inner.strip()
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert "<style" not in html and "style=" not in html
    assert "action=" not in html
    assert not re.search(r"(?:src|href)=\"(?:https?:)?//", html)


def test_script_uses_no_unsafe_sinks_or_storage() -> None:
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
        assert banned not in ctl.SCRIPT, banned
    assert 'credentials: "same-origin"' in ctl.SCRIPT
    m = re.search(r"TIMEOUT_MS = (\d+);", ctl.SCRIPT)
    assert m and int(m.group(1)) <= 20000


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def _elements() -> list[tuple[str, dict[str, str | None]]]:
    p = _Page()
    p.feed(ctl.PAGE)
    return p.elements


def test_controls_are_native_labelled_and_keyboard_reachable() -> None:
    els = _elements()
    labels = {a["for"] for t, a in els if t == "label"}
    for tag, attrs in els:
        if tag in {"input", "select"}:
            assert attrs.get("id") in labels, f"{tag} without <label for>: {attrs}"
        assert int(attrs.get("tabindex") or "0") <= 0 and attrs.get("tabindex") != "-1"
        assert attrs.get("role") not in {"button", "link"}
    for m in re.finditer(r"<button([^>]*)>(.*?)</button>", ctl.PAGE, re.S):
        assert 'type="' in m.group(1) and m.group(2).strip()
    status = next(a for t, a in els if a.get("id") == "status")
    assert status.get("role") == "status" and status.get("aria-live") == "polite"
    assert all(a.get("aria-labelledby") for t, a in els if t == "section")
    assert re.search(
        r"button:focus-visible[^{]*\{[^}]*outline:\s*\d+px solid", ctl.STYLE
    )
    # secrets are typed into password fields that opt out of storage
    assert ctl.PAGE.count('autocomplete="new-password"') == 2


def test_script_calls_only_existing_owner_routes(h: Harness) -> None:
    routes = {
        (method, route.path)
        for route in h.client.app.routes
        for method in getattr(route, "methods", ()) or ()
    }
    for method, path in ctl.CALLED_ROUTES:
        assert (method, path) in routes, (method, path)


# ---- the Workspace link widget (manifest pattern) -------------------------


def test_link_widget_is_in_the_manifest_as_a_markdown_widget() -> None:
    spec = widgets_manifest()[ctl.WIDGET_ID]
    assert spec["type"] == "markdown"
    assert spec["endpoint"] == ctl.LINK_PATH.lstrip("/")
    assert spec["source"] == "import-wizard"
    assert spec["disableRetrievalForCopilot"] is True
    assert spec["params"] == []


# ---- behaviour under node --------------------------------------------------

HARNESS = r"""
const vm = require("node:vm");
const fs = require("node:fs");
const src = fs.readFileSync(process.argv[2], "utf8");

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
const document = { getElementById: byId, createElement: (t) => new El(t),
  activeElement: null };
const text = (n) => n._text + n.children.map(text).join(" ");
const allText = () => Object.values(ids).map(text).join(" ");
const buttons = (n) => (n.tag === "button" ? [n] : []).concat(...n.children.map(buttons));

const G1 = "00000000-0000-0000-0000-000000000001";
const G2 = "00000000-0000-0000-0000-000000000002";
const ACCOUNT = "00000000-0000-0000-0000-0000000a11ce";
const calls = [];
function answer(url, opts) {
  const body = opts.body ? JSON.parse(opts.body) : null;
  if (url.endsWith("owner/session")) return { csrf_token: "csrf-synthetic" };
  if (url.endsWith("/status")) return { provider: "snaptrade", connection_state: "ready",
    blocked: false, policy_epoch: 3, total_value: "8675309-canary" };
  if (url.endsWith("/lifecycle")) return { pause: { effect: "pause-effect-text" },
    local_disconnect: { effect: "local-disconnect-effect-text" } };
  if (url.endsWith("erasure/preview")) return { preview: {
      accounts: [{ account_id: "acct-id-canary", label: "Brokerage ...0001" }],
      evidence: { source_transactions: 4 }, derived: { account_snapshots: 2 },
      preserved: { summary: "preserved-text", counts: { csv_rows: 9 } },
      retained: "retained-text",
      backups: { rolling_days: 35, policy: "backup-policy-text",
                 entries: [{ path: "backup-path-canary" }] } },
    preview_sha256: "f".repeat(64), confirm_token: "tok-synthetic",
    confirmation_word: "erase", expires_at: "2026-12-18T10:10:00+00:00" };
  if (url.endsWith("erasure/confirm")) return { status: "erased", notice: "vendor-notice" };
  if (url.includes("owner/pointer-rollback") && opts.method === "GET") return {
    account_id: ACCOUNT, resource: "positions", effective_generation_id: G2,
    rolled_back: false, generations: [
      { generation_id: G2, generation_no: 2, effective: true, source_kind: "snaptrade",
        receipt_status: "committed", completeness: "complete", row_count: 5 },
      { generation_id: G1, generation_no: 1, effective: false, source_kind: "csv_import",
        receipt_status: "committed", completeness: "complete", row_count: 4,
        suggested: true }], decisions: [] };
  if (url.includes("owner/pointer-rollback")) return { applied: body.dry_run === false,
    from_generation_no: 2, to_generation_no: 1, to_source_kind: "csv_import" };
  return { message: "policy updated", policy_epoch: 4, notice: "disconnect-notice" };
}
function fakeFetch(url, opts) {
  calls.push({ url, method: opts.method, headers: opts.headers,
    credentials: opts.credentials, body: opts.body ? JSON.parse(opts.body) : null });
  return Promise.resolve({ ok: true, status: 200, json: async () => answer(url, opts) });
}
class AC { constructor() { this.signal = new El("signal"); } abort() {} }
const ctx = vm.createContext({ document, fetch: fakeFetch, setTimeout: () => 0,
  clearTimeout: () => {}, AbortController: AC, encodeURIComponent, Object, JSON,
  String, Array, RegExp, Promise, Math });
vm.runInContext(src, ctx);
const tick = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
const posts = (part) => calls.filter((c) => c.method === "POST" && c.url.includes(part));

(async () => {
  const out = {};
  byId("token").value = "t"; byId("secret").value = "s";
  byId("login-form").fire("submit");
  await tick();
  out.signedIn = !byId("controls").hidden;
  out.lifecycleShown = allText().includes("local-disconnect-effect-text");

  // pause / resume / consent
  byId("pause").click(); await tick();
  byId("resume").click(); await tick();
  byId("policy-version").value = "v1"; byId("resources").value = "positions, balances";
  byId("consent-approve").click(); await tick();
  byId("consent-revoke").click(); await tick();

  // disconnect: refused without the typed word, sent with it
  byId("disconnect").click(); await tick();
  out.disconnectWithoutWord = posts("/disconnect").length;
  byId("disconnect-word").value = "disconnect";
  byId("disconnect").click(); await tick();
  out.disconnectBodies = posts("/disconnect").map((c) => c.body);

  // erasure: confirm is unavailable before a preview
  out.eraseDisabledBeforePreview = byId("erase").disabled;
  byId("erase-word").value = "erase";
  byId("erase").fire("click"); await tick();   // even a forced click
  out.confirmBeforePreview = posts("erasure/confirm").length;
  byId("erase-preview-btn").click(); await tick();
  out.eraseDisabledAfterPreview = byId("erase").disabled;
  out.previewText = text(byId("erase-preview")) + " " + text(byId("erase-digest"));
  byId("erase-word").value = "yes";
  byId("erase").click(); await tick();
  out.confirmWithWrongWord = posts("erasure/confirm").length;
  byId("erase-word").value = "erase";
  byId("erase").click(); await tick();
  out.confirmBodies = posts("erasure/confirm").map((c) => c.body);
  out.eraseDisabledAfterConfirm = byId("erase").disabled;

  // rollback: load chain, pick target, dry run, then apply the same request
  byId("rb-account").value = ACCOUNT; byId("rb-resource").value = "positions";
  byId("rb-load").click(); await tick();
  out.rbGet = calls.filter((c) => c.method === "GET" && c.url.includes("pointer-rollback?"))
    .map((c) => c.url);
  const choose = buttons(byId("rb-rows")).filter((b) => b.dataset.gen === G1)[0];
  out.chooseButtons = buttons(byId("rb-rows")).map((b) => b.attrs["aria-label"]);
  out.applyDisabledBeforeCheck = byId("rb-apply").disabled;
  byId("rb-word").value = "rollback";
  byId("rb-apply").fire("click"); await tick();
  out.applyBeforeCheck = posts("pointer-rollback").length;
  choose.click();
  byId("rb-reason").value = "synthetic reason";
  byId("rb-check").click(); await tick();
  out.applyDisabledAfterCheck = byId("rb-apply").disabled;
  // changing the reason after the dry run invalidates it
  byId("rb-reason").value = "changed reason"; byId("rb-reason").fire("input");
  out.applyDisabledAfterEdit = byId("rb-apply").disabled;
  byId("rb-apply").fire("click"); await tick();
  out.postsAfterEdit = posts("pointer-rollback").length;
  byId("rb-check").click(); await tick();
  byId("rb-word").value = "nope";
  byId("rb-apply").click(); await tick();
  out.postsWithWrongWord = posts("pointer-rollback").length;
  byId("rb-word").value = "rollback";
  byId("rb-apply").click(); await tick();
  out.rbBodies = posts("pointer-rollback").map((c) => c.body);

  out.posts = calls.filter((c) => c.method === "POST").map((c) => ({
    path: c.url, csrf: c.headers["X-CSRF-Token"] || null, credentials: c.credentials }));
  out.allText = allText();
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> dict:
    if NODE is None:
        msg = "node is required for the behavioural owner-controls tests"
        if os.environ.get("CI") or os.environ.get("PDP_REQUIRE_NODE"):
            pytest.fail(msg)
        pytest.skip(msg)
    tmp = tmp_path_factory.mktemp("controls")
    (tmp / "controls.js").write_text(ctl.SCRIPT, encoding="utf-8")
    (tmp / "harness.js").write_text(HARNESS, encoding="utf-8")
    res = subprocess.run(  # nosec B603
        [NODE, str(tmp / "harness.js"), str(tmp / "controls.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_sign_in_shows_controls_and_lifecycle_text(run) -> None:
    assert run["signedIn"] is True
    assert run["lifecycleShown"] is True


def test_every_mutation_carries_the_csrf_token_and_same_origin_cookie(run) -> None:
    mutations = [p for p in run["posts"] if not p["path"].endswith("owner/session")]
    assert mutations
    for p in mutations:
        assert p["csrf"] == "csrf-synthetic", p
        assert p["credentials"] == "same-origin"
    paths = {p["path"] for p in run["posts"]}
    for suffix in (
        "connectors/snaptrade/pause",
        "connectors/snaptrade/resume",
        "connectors/snaptrade/consent",
        "connectors/snaptrade/consent/revoke",
    ):
        assert "../" + suffix in paths, suffix


def test_disconnect_needs_the_typed_confirmation(run) -> None:
    assert run["disconnectWithoutWord"] == 0
    assert run["disconnectBodies"] == [{"confirm": "disconnect"}]


def test_erasure_confirms_only_the_previewed_digest_with_its_token(run) -> None:
    assert run["eraseDisabledBeforePreview"] is True
    assert run["confirmBeforePreview"] == 0
    assert run["eraseDisabledAfterPreview"] is False
    assert run["confirmWithWrongWord"] == 0
    assert run["confirmBodies"] == [
        {
            "preview_sha256": "f" * 64,
            "confirm_token": "tok-synthetic",
            "confirm": "erase",
        }
    ]
    # the token is single use: a second erasure needs a fresh preview
    assert run["eraseDisabledAfterConfirm"] is True


def test_erasure_preview_shows_counts_and_policy_text_only(run) -> None:
    shown = run["previewText"]
    for expected in (
        "Brokerage ...0001",
        "source_transactions",
        "account_snapshots",
        "preserved-text",
        "retained-text",
        "backup-policy-text",
        "f" * 64,
    ):
        assert expected in shown, expected
    for hidden in ("acct-id-canary", "backup-path-canary", "tok-synthetic"):
        assert hidden not in run["allText"], hidden


def test_status_renders_only_the_allowlisted_fields(run) -> None:
    assert "ready" in run["allText"]
    assert "8675309-canary" not in run["allText"]


def test_rollback_applies_only_the_dry_run_checked_request(run) -> None:
    assert run["rbGet"] == [
        "../owner/pointer-rollback?account_id="
        "00000000-0000-0000-0000-0000000a11ce&resource=positions"
    ]
    # the effective generation cannot be chosen as a target
    assert run["chooseButtons"] == ["Choose generation 1"]
    assert run["applyDisabledBeforeCheck"] is True
    assert run["applyBeforeCheck"] == 0
    assert run["applyDisabledAfterCheck"] is False
    assert run["applyDisabledAfterEdit"] is True
    assert run["postsAfterEdit"] == 1  # only the first dry run
    assert run["postsWithWrongWord"] == 2  # two dry runs, no apply
    base = {
        "account_id": "00000000-0000-0000-0000-0000000a11ce",
        "resource": "positions",
        "to_generation_id": "00000000-0000-0000-0000-000000000001",
        "expected_current_generation_id": "00000000-0000-0000-0000-000000000002",
    }
    first, second, applied = run["rbBodies"]
    assert first == {**base, "reason": "synthetic reason", "dry_run": True}
    assert second == {**base, "reason": "changed reason", "dry_run": True}
    assert applied == {**base, "reason": "changed reason", "dry_run": False}

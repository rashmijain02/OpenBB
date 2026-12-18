"""Pending state (<= 20 s) and keyboard operation of the owner console (#1651).

Covers SC-008, NFR-007 and AT-26 for the Workspace review/consent controls
served by ``owner_console`` (the account-mapping accept/map/exclude page).

Two layers, no browser dependency:

* static contract checks on the served HTML/CSS/JS (native controls, names,
  labels, focus style, live region, no positive tabindex);
* behavioural checks that execute the served ``console.js`` under Node with a
  small fake DOM, fake clock and fake ``fetch`` (skipped when ``node`` is not
  installed). Synthetic data only; nothing touches a network or database.

Enter and Space activate a native ``<button>`` as a click in every browser, so
the keyboard contract is "every control is a native, named, focusable button
or input, and no control relies on a non-native element or mouse-only event".
"""

# ruff: noqa: D103, S603, S607

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import owner_console as oc

NODE = shutil.which("node")


@pytest.fixture
def node_bin() -> str:
    """Node path; a missing node fails (not skips) when CI/PDP_REQUIRE_NODE is set."""
    if NODE is None:
        msg = "node is required for the behavioural console tests"
        if os.environ.get("CI") or os.environ.get("PDP_REQUIRE_NODE"):
            pytest.fail(msg)
        pytest.skip(msg)
    return NODE


INTERACTIVE = {"button", "input", "a", "select", "textarea"}


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def _page() -> _Page:
    p = _Page()
    p.feed(oc.PAGE)
    return p


def _by(tag: str):
    return [a for t, a in _page().elements if t == tag]


# ---- static keyboard / accessible-name contract (NFR-007, AT-26) ----------


def test_only_native_controls_and_no_positive_tabindex() -> None:
    for tag, attrs in _page().elements:
        if "tabindex" in attrs:
            assert int(attrs["tabindex"] or "0") <= 0, f"positive tabindex on {tag}"
        # a click-handling pseudo control would need role=button on a non-button
        assert attrs.get("role") not in {"button", "link"}, tag
        assert "onclick" not in attrs and "onkeydown" not in attrs
    # no control is removed from the tab order
    assert all(
        a.get("tabindex") != "-1" for t, a in _page().elements if t in INTERACTIVE
    )


def test_every_input_has_a_label_and_every_button_a_name() -> None:
    labels = {a["for"] for a in _by("label")}
    for a in _by("input"):
        assert a.get("id") in labels, f"input without <label for>: {a}"
    assert _by("button"), "no buttons in the page"
    # static buttons have visible text (checked against raw markup)
    for m in re.finditer(r"<button[^>]*>(.*?)</button>", oc.PAGE, re.S):
        assert m.group(1).strip(), "static button without text"


def test_status_region_is_announced_and_text_not_colour_only() -> None:
    status = next(a for a in _by("p") if a.get("id") == "status")
    assert status.get("role") == "status"
    assert status.get("aria-live") == "polite"
    # headings/sections/table are labelled landmarks for screen readers
    assert all(a.get("aria-labelledby") for a in _by("section"))
    assert "<caption>" in oc.PAGE and 'scope="col"' in oc.PAGE
    # state is carried by text, never by colour alone: the stylesheet sets no
    # state-specific colours (only the page and note colours)
    assert not re.search(r"\.(error|ok|warn|success|danger)\b", oc.STYLE)


def test_visible_focus_state_for_buttons_and_inputs() -> None:
    assert re.search(
        r"button:focus-visible[^{]*\{[^}]*outline:\s*\d+px solid", oc.STYLE
    )
    assert re.search(r"input:focus-visible", oc.STYLE)
    assert not re.search(r"outline:\s*(none|0)\b", oc.STYLE)


def test_dynamic_buttons_are_native_and_named_in_script() -> None:
    js = oc.SCRIPT
    assert 'createElement("button")' in js
    assert 'b.type = "button"' in js
    assert 'setAttribute("aria-label"' in js
    # no other element type gets a click/key handler
    assert not re.search(
        r'createElement\("(div|span|td|tr|a)"\)[^;]*addEventListener', js
    )
    assert "tabindex" not in js.lower()


# ---- behavioural harness under node (SC-008, AT-26) -----------------------

HARNESS = r"""
const vm = require("node:vm");
const fs = require("node:fs");
const [src, scenario] = [fs.readFileSync(process.argv[2], "utf8"), process.argv[3]];

let focused = null;
const contains = (n, t) => n === t || n.children.some((c) => contains(c, t));
class El {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attrs = {}; this.listeners = {};
    this.dataset = {}; this.hidden = false; this.value = ""; this._text = "";
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); if (v === "") this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) {
    if (focused && contains(c, focused)) focused = null;   // a removed node loses focus
    this.children = this.children.filter((x) => x !== c);
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  click() { (this.listeners.click || []).forEach((f) => f({})); }
  focus() { focused = this; }
}
const ids = {};
for (const id of ["status","login","login-form","token","secret","review",
                  "household","reload","logout","rows"]) ids[id] = new El(id);
ids.review.hidden = true;
const document = { getElementById: (i) => ids[i], createElement: (t) => new El(t),
  get activeElement() { return focused; } };

let now = 0, nextTimer = 1; const timers = new Map();
const setT = (f, ms) => { const id = nextTimer++; timers.set(id, { at: now + ms, f }); return id; };
const clrT = (id) => timers.delete(id);
const tick = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
const advance = async (ms) => {
  const end = now + ms;
  for (;;) {
    await tick();
    const due = [...timers.entries()].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    if (!due) break;
    now = due[1].at; timers.delete(due[0]); due[1].f();
  }
  now = end; await tick();
};

const calls = [];
let slow = 0;   // ms until a decision (POST) is answered; Infinity = never
const mkRow = (state) => ({ account: "acct ****1234", account_ref: "acct_" + "a".repeat(24),
  state, review: "needs review", suggested_account: "-", suggested_account_id: "sugg-1",
  coverage: "full", decision_status: "pending" });
let getData = [mkRow("excluded")];
function fakeFetch(url, opts) {
  calls.push({ url, method: opts.method });
  return new Promise((resolve, reject) => {
    const answer = () => {
      let data = {};
      if (url.endsWith("owner/session")) data = { csrf_token: "csrf-synthetic" };
      else if (opts.method === "GET") data = getData;
      resolve({ ok: true, status: 200, json: async () => data });
    };
    opts.signal.addEventListener("abort", () => {
      const e = new Error("aborted"); e.name = "AbortError"; reject(e);
    });
    if (opts.method !== "POST" || url.endsWith("owner/session")) return answer();
    if (slow === Infinity) return;
    if (slow > 0) setT(answer, slow); else answer();   // a late answer is a no-op after abort
  });
}
class AC { constructor() { this.signal = new El("signal"); }
  abort() { this.signal.listeners.abort.forEach((f) => f()); } }
const ctx = vm.createContext({ document, fetch: fakeFetch, setTimeout: setT, clearTimeout: clrT,
  AbortController: AC, Object, JSON, String, Array, RegExp, Promise, Math });
vm.runInContext(src, ctx);

const out = {};
const status = () => ids.status.textContent;
const busy = () => ids.review.attrs["aria-busy"] || null;
const buttons = () => ids.rows.children.flatMap((tr) => tr.children.flatMap((td) => td.children));
const byText = (t) => buttons().find((b) => b.textContent === t);
const posts = () => calls.filter((c) => c.method === "POST" && c.url.includes("/decision")).length;

(async () => {
  ids.token.value = "t"; ids.secret.value = "s";
  ids["login-form"].listeners.submit[0]({ preventDefault() {} });
  await advance(0);
  out.signedIn = !ids.review.hidden;
  out.buttons = buttons().map((b) => ({ tag: b.tag, type: b.type, text: b.textContent,
    label: b.attrs["aria-label"], tabindex: b.attrs.tabindex === undefined ? null : b.attrs.tabindex,
    hasClick: (b.listeners.click || []).length }));
  const before = calls.length;
  if (["slow_resolves", "never_answers", "late_answer", "render_throws"].includes(scenario)) {
    slow = scenario === "never_answers" ? Infinity : scenario === "late_answer" ? 25000 : 19000;
    const exclude = byText("Exclude");
    exclude.click();
    await advance(1000);
    out.pendingStatus = status(); out.pendingBusy = busy();
    out.reviewStillShown = !ids.review.hidden;
    exclude.click();               // duplicate while pending is ignored
    out.postsWhilePending = posts();
    if (scenario === "render_throws") getData = [null];
    ids.reload.click();            // other controls stay usable while pending
    await advance(0);
    out.reloadFetched = calls.slice(before).some((c) => c.method === "GET");
    out.statusAfterReload = status();
    out.busyAfterReload = busy();  // POST still in flight (and, if it threw, render failed)
    getData = [mkRow("included")];
    await advance(18500);          // t = 19.5 s
    out.at195 = { status: status(), busy: busy(), timers: timers.size };
    if (scenario !== "slow_resolves") {
      await advance(1000);         // t = 20.5 s: abort fired at 20 s
      out.at205 = { status: status(), busy: busy() };
    }
    if (scenario === "late_answer") {
      await advance(5000);         // t = 25.5 s: the server answers late
      out.at255 = { status: status(), busy: busy(), posts: posts() };
    }
    if (scenario === "never_answers") {   // retry is possible after the timeout
      slow = 0; const n = calls.length; byText("Exclude").click(); await advance(0);
      out.retryPosted = calls.slice(n).some((c) => c.method === "POST");
    }
  }
  if (scenario === "focus_kept") {
    getData = [mkRow("included")];       // after the decision the account is included
    const accept = byText("Accept as new");
    ids.household.value = "hh1";
    accept.focus(); accept.click(); await advance(0);
    out.focusIsNewButton = focused !== null && focused !== accept && focused.tag === "button";
    out.focusRef = focused && focused.dataset.ref;
    out.focusText = focused && focused.textContent;
    out.focusInDom = focused !== null && buttons().includes(focused);
  }
  if (scenario === "focus_row_gone") {
    getData = [];
    const ex = byText("Exclude"); ex.focus(); ex.click(); await advance(0);
    out.focusOnReload = focused === ids.reload;
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def _run(tmp_path: Path, scenario: str, node: str) -> dict:
    (tmp_path / "console.js").write_text(oc.SCRIPT, encoding="utf-8")
    (tmp_path / "harness.js").write_text(HARNESS, encoding="utf-8")
    res = subprocess.run(  # noqa: S603  # nosec B603
        [node, str(tmp_path / "harness.js"), str(tmp_path / "console.js"), scenario],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


TIMEOUT_TEXT = (
    "No answer within 20 seconds; the decision may or may not have been recorded. "
    "Reload to check before retrying."
)


def test_rendered_controls_are_native_named_and_focusable(tmp_path, node_bin) -> None:
    out = _run(tmp_path, "slow_resolves", node_bin)
    assert out["signedIn"] is True
    labels = {b["text"] for b in out["buttons"]}
    assert {"Accept as new", "Map to suggested", "Exclude"} <= labels
    for b in out["buttons"]:
        assert b["tag"] == "button" and b["type"] == "button"
        assert b["tabindex"] is None  # natural tab order
        assert b["hasClick"] == 1  # click == Enter/Space activation
        assert b["text"] in b["label"] and "****1234" in b["label"]


def test_pending_state_under_20_seconds_stays_usable_and_resolves(
    tmp_path, node_bin
) -> None:
    out = _run(tmp_path, "slow_resolves", node_bin)
    # at t=1s of a 19s operation: visible text + busy flag, page still shown
    assert out["pendingStatus"].startswith("Recording: Exclude")
    assert out["pendingBusy"] == "true"
    assert out["reviewStillShown"] is True
    assert out["postsWhilePending"] == 1  # the duplicate activation was ignored
    assert out["reloadFetched"] is True  # other controls remain operable
    # a Reload during the pending decision must not replace the pending text
    assert out["statusAfterReload"].startswith("Recording: Exclude")
    assert out["busyAfterReload"] == "true"
    # t=19.5s: answered at 19s, reload finished, every timeout timer cleared
    assert out["at195"]["busy"] is None
    assert out["at195"]["status"] == "1 account(s) listed."
    assert out["at195"]["timers"] == 0


def test_operation_with_no_answer_times_out_cleanly_within_20s(
    tmp_path, node_bin
) -> None:
    out = _run(tmp_path, "never_answers", node_bin)
    assert out["pendingStatus"].startswith("Recording: Exclude")
    assert out["at195"]["busy"] == "true"  # still pending before the 20 s budget
    assert out["at205"]["busy"] is None
    assert out["at205"]["status"] == TIMEOUT_TEXT
    assert out["retryPosted"] is True  # not stuck busy after the timeout


def test_late_answer_after_timeout_is_not_shown_as_recorded(tmp_path, node_bin) -> None:
    out = _run(tmp_path, "late_answer", node_bin)
    assert out["at205"]["status"] == TIMEOUT_TEXT
    assert out["at255"]["status"] == TIMEOUT_TEXT  # unchanged after the late answer
    assert "Recorded" not in out["at255"]["status"]
    assert out["at255"]["busy"] is None and out["at255"]["posts"] == 1


def test_busy_flag_survives_a_render_failure_while_a_decision_is_pending(
    tmp_path, node_bin
) -> None:
    out = _run(tmp_path, "render_throws", node_bin)
    # the reload's render threw, but the decision is still in flight
    assert out["busyAfterReload"] == "true"
    assert out["statusAfterReload"].startswith("Recording: Exclude")
    assert out["at195"]["busy"] is None  # released exactly once when all settle


def test_focus_returns_to_the_same_accounts_control_after_rerender(
    tmp_path, node_bin
) -> None:
    out = _run(tmp_path, "focus_kept", node_bin)
    assert out["focusIsNewButton"] is True and out["focusInDom"] is True
    assert out["focusRef"] == "acct_" + "a" * 24
    # the clicked "Accept as new" button is gone (account now included):
    # focus moves to the same account's remaining control
    assert out["focusText"] == "Exclude"


def test_focus_falls_back_to_reload_when_the_row_is_gone(tmp_path, node_bin) -> None:
    assert _run(tmp_path, "focus_row_gone", node_bin)["focusOnReload"] is True


def test_timeout_constant_is_within_the_20s_budget() -> None:
    m = re.search(r"TIMEOUT_MS = (\d+);", oc.SCRIPT)
    assert m and int(m.group(1)) <= 20000

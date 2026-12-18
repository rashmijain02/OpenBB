"""Same-origin owner console for account-mapping accept/exclude (#1612).

Workspace widget forms cannot send ``X-CSRF-Token`` (and must never gain a
form path), so the mapping decision route of #1566 is API-only. This module
serves a small static page from the same origin that calls the *existing*
routes with the owner's own session:

* ``POST /owner/session``   opens the owner session (owner secret in the body,
  the widget token as the usual bearer); the CSRF token it returns is held in
  page memory only;
* ``GET  /advisor/connectors/snaptrade/accounts`` lists the review rows (the
  route already masks labels; the page shows only masked fields);
* ``POST /connectors/snaptrade/accounts/{ref}/decision`` records a decision
  with the session cookie and ``X-CSRF-Token``, so the existing owner gate,
  the double policy-epoch fence and the body validation all still apply.

Nothing here decides anything. The three GET routes below serve constant
bytes: no store, no session, no broker and no connector is touched, and no
account data is embedded (the shell is open like ``/health`` because a browser
navigation cannot send a bearer header; the data routes stay token-gated).
Scripts and styles are separate same-origin files, so the CSP needs no
``unsafe-inline``. Rendering uses ``textContent`` only. The widget token and
owner secret are typed into password fields and never stored (no cookie,
``localStorage`` or URL). Not exposed to AI or MCP (``capability_policy.json``).

Residual risks (documented, not removed):

* The console shares an origin with the Workspace frontend, AI-rendered content
  and SitePing behind the gateway (``/import/owner/console``). COOP/CORP
  ``same-origin``, the CSP and ``X-Frame-Options`` stop other windows framing
  or holding the console, but a script already running on that origin is
  same-origin by definition. A dedicated owner origin (own host or port, with
  its own cookie) is the stronger option.
* Phishing: a look-alike page can ask for the owner secret. Open the console
  only from a bookmark.
* Browsers ignore ``autocomplete="off"`` on password fields. The inputs use
  ``new-password``, but a password manager may still offer to save them; decline.
* The session cookie path defaults to ``/import`` (gateway mount). Served
  directly (for example on port 6140) the browser does not send that cookie to
  ``/connectors/...`` and decisions return 403; set
  ``IMPORT_WIZARD_OWNER_COOKIE_PATH=/`` for a direct loopback deployment.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import Response

CONSOLE_PATH = "/owner/console"
SCRIPT_PATH = "/owner/console/console.js"
STYLE_PATH = "/owner/console/console.css"
CONSOLE_PATHS = frozenset({CONSOLE_PATH, SCRIPT_PATH, STYLE_PATH})

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; form-action 'none'; base-uri 'none'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # Other windows on this origin (Workspace frontend, SitePing) must not
    # keep a handle to the console window or embed its assets.
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owner console: account mapping</title>
<link rel="stylesheet" href="console/console.css">
</head>
<body>
<main>
<h1>Account mapping review</h1>
<p class="note">Fidelity via SnapTrade, read-only. Labels are masked. Discovered
accounts stay excluded until you accept them.</p>
<p id="status" role="status" aria-live="polite"></p>
<section id="login" aria-labelledby="login-h">
<h2 id="login-h">Owner sign in</h2>
<form id="login-form" autocomplete="off">
<label for="token">Widget token</label>
<input id="token" type="password" autocomplete="new-password" required>
<label for="secret">Owner secret</label>
<input id="secret" type="password" autocomplete="new-password" required>
<button type="submit">Sign in</button>
</form>
</section>
<section id="review" hidden aria-labelledby="review-h">
<h2 id="review-h">Review items</h2>
<label for="household">Household id (needed to accept an account as new)</label>
<input id="household" type="text" autocomplete="off" maxlength="64"
pattern="[A-Za-z0-9._:\\-]{1,64}">
<p><button type="button" id="reload">Reload</button>
<button type="button" id="logout">Sign out</button></p>
<table>
<caption>Discovered accounts</caption>
<thead><tr><th scope="col">Account</th><th scope="col">State</th>
<th scope="col">Review</th><th scope="col">Suggested match</th>
<th scope="col">Coverage</th><th scope="col">Decision</th>
<th scope="col">Actions</th></tr></thead>
<tbody id="rows"></tbody>
</table>
</section>
</main>
<script src="console/console.js"></script>
</body>
</html>
"""

STYLE = """body{font:16px/1.4 system-ui,sans-serif;margin:0;padding:1rem;\
background:#fff;color:#111}
main{max-width:70rem;margin:0 auto}
label{display:block;margin-top:.75rem}
input{font:inherit;padding:.4rem;width:100%;max-width:26rem}
button{font:inherit;padding:.4rem .8rem;margin:.2rem .2rem .2rem 0;cursor:pointer}
button:focus-visible,input:focus-visible{outline:3px solid #0a58ca;outline-offset:2px}
button[disabled]{cursor:not-allowed}
table{border-collapse:collapse;width:100%}
th,td{border:1px solid #888;padding:.4rem;text-align:left;vertical-align:top}
.note{color:#444}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}\
.note{color:#bbb}input,button{background:#222;color:#eee;border:1px solid #888}}
"""

SCRIPT = """"use strict";
(function () {
  var BASE = "../";
  var token = "";
  var csrf = "";
  var busy = false;
  var TIMEOUT_MS = 20000;
  var $ = function (id) { return document.getElementById(id); };

  function say(text) { $("status").textContent = text; }
  // list/loading text never overwrites the text of a decision that is pending
  function sayIdle(text) { if (!busy) { say(text); } }

  function headers(extra) {
    var h = { "Authorization": "Bearer " + token };
    if (extra) { Object.keys(extra).forEach(function (k) { h[k] = extra[k]; }); }
    return h;
  }

  function call(method, path, body, withCsrf) {
    var extra = {};
    if (body !== null) { extra["Content-Type"] = "application/json"; }
    if (withCsrf) { extra["X-CSRF-Token"] = csrf; }
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, TIMEOUT_MS);
    return fetch(BASE + path, {
      signal: ctl.signal,
      method: method,
      headers: headers(extra),
      body: body === null ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error"
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        return { ok: res.ok, status: res.status, data: data };
      });
    }).then(function (out) {
      clearTimeout(timer);
      return out;
    }, function (err) {
      clearTimeout(timer);
      throw err;
    });
  }

  function neterr(err) {
    return err && err.name === "AbortError"
      ? "No answer within 20 seconds; the decision may or may not have been recorded. "
        + "Reload to check before retrying."
      : "Network error.";
  }

  var inflight = 0;
  function pending(on) {
    var r = $("review");
    inflight = Math.max(0, inflight + (on ? 1 : -1));
    if (inflight) { r.setAttribute("aria-busy", "true"); } else { r.removeAttribute("aria-busy"); }
  }

  function fail(res) {
    var m = res.data && typeof res.data.message === "string" ? res.data.message : "";
    return "Refused (" + res.status + ")" + (m ? ": " + m : "");
  }

  function cell(tr, text) {
    var td = document.createElement("td");
    td.textContent = text === null || text === undefined || text === "" ? "-" : String(text);
    tr.appendChild(td);
    return td;
  }

  function action(td, row, label, body, needsHousehold) {
    var b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.setAttribute("aria-label", label + ": " + String(row.account));
    b.dataset.ref = String(row.account_ref);
    b.dataset.act = label;
    b.addEventListener("click", function () {
      var payload = Object.assign({}, body);
      if (needsHousehold) {
        var hh = $("household").value.trim();
        if (!/^[A-Za-z0-9._:-]{1,64}$/.test(hh)) {
          say("Enter a valid household id before accepting an account as new.");
          $("household").focus();
          return;
        }
        payload.household_id = hh;
      }
      decide(row, label, payload);
    });
    td.appendChild(b);
    ctls.push(b);
  }

  var ctls = [];

  function focusKey() {
    var a = document.activeElement;
    return a && a.dataset && a.dataset.ref ? { ref: a.dataset.ref, act: a.dataset.act } : null;
  }

  // Re-rendering destroys the focused button; put focus back on the same
  // account's control (same action, else any), else on Reload.
  function restoreFocus(key) {
    if (!key) { return; }
    var same = ctls.filter(function (b) { return b.dataset.ref === key.ref; });
    var pick = same.filter(function (b) { return b.dataset.act === key.act; })[0] || same[0];
    (pick || $("reload")).focus();
  }

  function render(rows) {
    var key = focusKey();
    ctls = [];
    var tbody = $("rows");
    while (tbody.firstChild) { tbody.removeChild(tbody.firstChild); }
    if (!rows.length) { sayIdle("No discovered accounts to review."); restoreFocus(key); return; }
    rows.forEach(function (row) {
      var tr = document.createElement("tr");
      cell(tr, row.account);
      cell(tr, row.state);
      cell(tr, row.review);
      cell(tr, row.suggested_account);
      cell(tr, row.coverage);
      cell(tr, row.decision_status);
      var td = cell(tr, "");
      td.textContent = "";
      if (row.state !== "included") {
        action(td, row, "Accept as new", { action: "include_new" }, true);
        if (typeof row.suggested_account_id === "string" && row.suggested_account_id) {
          action(td, row, "Map to suggested",
            { action: "map_existing", target_account_id: row.suggested_account_id });
        }
      }
      action(td, row, "Exclude", { action: "exclude" });
      tr.dataset.ref = row.account_ref;
      tbody.appendChild(tr);
    });
    sayIdle(rows.length + " account(s) listed.");
    restoreFocus(key);
  }

  function load() {
    pending(true);
    sayIdle("Loading accounts ...");
    return call("GET", "advisor/connectors/snaptrade/accounts", null, false)
      .then(function (res) {
        if (!res.ok || !Array.isArray(res.data)) { sayIdle(fail(res)); return; }
        render(res.data);
      }).catch(function (err) { sayIdle(neterr(err)); })
      .finally(function () { pending(false); });
  }

  function decide(row, label, body) {
    if (busy || !/^acct_[0-9a-f]{24}$/.test(String(row.account_ref))) { return; }
    busy = true;
    pending(true);
    say("Recording: " + label + " ...");
    call("POST", "connectors/snaptrade/accounts/" + row.account_ref + "/decision",
      body, true).then(function (res) {
      busy = false;
      if (!res.ok) { say(fail(res)); return; }
      say("Recorded: " + label + ". Reloading.");
      return load();
    }).catch(function (err) { busy = false; say(neterr(err)); })
      .finally(function () { pending(false); });
  }

  $("login-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    token = $("token").value;
    var secret = $("secret").value;
    $("secret").value = "";
    say("Signing in ...");
    call("POST", "owner/session", { secret: secret }, false).then(function (res) {
      if (!res.ok || typeof res.data.csrf_token !== "string") {
        token = "";
        say(fail(res));
        return;
      }
      csrf = res.data.csrf_token;
      $("token").value = "";
      $("login").hidden = true;
      $("review").hidden = false;
      say("Signed in.");
      return load();
    }).catch(function (err) { token = ""; say(neterr(err)); });
  });

  $("reload").addEventListener("click", function () { load(); });

  $("logout").addEventListener("click", function () {
    call("POST", "owner/session/end", null, true).then(function () {
      token = ""; csrf = "";
      $("rows").textContent = "";
      $("review").hidden = true;
      $("login").hidden = false;
      say("Signed out.");
    }).catch(function (err) { say(neterr(err)); });
  });
})();
"""


def register(app: FastAPI) -> None:
    """Add the constant, side-effect-free console shell routes."""

    def serve(body: str, media_type: str) -> Response:
        return Response(body, media_type=media_type, headers=SECURITY_HEADERS)

    @app.get(CONSOLE_PATH)
    def console_page() -> Response:
        return serve(PAGE, "text/html; charset=utf-8")

    @app.get(SCRIPT_PATH)
    def console_script() -> Response:
        return serve(SCRIPT, "text/javascript; charset=utf-8")

    @app.get(STYLE_PATH)
    def console_style() -> Response:
        return serve(STYLE, "text/css; charset=utf-8")

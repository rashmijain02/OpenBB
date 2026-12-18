"""Same-origin owner controls page (#1694): consent, pause, disconnect, erasure, rollback.

The owner write actions of FS-017 (#1558), FS-038 (#1579), FS-039 (#1580) and
the pointer rollback (#1640) had routes but no UI (parity audit #1687,
section 6). Workspace widget forms cannot send ``X-CSRF-Token``, so, like the
account-mapping console of #1612 (:mod:`.owner_console`), this module serves a
small static page from the same origin that calls the *existing* routes with
the owner's own session:

* ``POST /owner/session`` opens the session; its CSRF token lives in page
  memory only and every mutation sends it as ``X-CSRF-Token``;
* ``GET /connectors/snaptrade/status`` and ``/lifecycle`` (widget token) show
  the D5 status allowlist and the owner-facing text of each lifecycle action;
* ``POST /connectors/snaptrade/consent`` | ``consent/revoke`` | ``pause`` |
  ``resume`` | ``reconnect``;
* ``POST /connectors/snaptrade/disconnect`` shows the local-disconnect effect
  first and is sent only after the owner types ``disconnect``;
* ``POST /connectors/snaptrade/erasure/preview`` then ``erasure/confirm``: the
  confirm button stays disabled until a preview is shown, and the confirm body
  carries that preview's ``preview_sha256`` and ``confirm_token`` plus the
  typed word ``erase``; the token is dropped after one attempt;
* ``GET /owner/pointer-rollback/accounts`` (owner session + CSRF) fills the
  rollback account picker with the owner's accounts (masked label and id, #1716);
* ``GET /owner/pointer-rollback`` lists a chain (owner session cookie, no
  amounts); ``POST /owner/pointer-rollback`` runs a ``dry_run`` first, and the
  apply is enabled only for that exact checked request, after the owner types
  ``rollback``. Any edit to the request disables it again.

Nothing here decides anything: the routes keep every owner gate, fence and
validation. Sign-out shows a refused or failed ``/owner/session/end`` and
keeps the page (the server session would otherwise stay alive until its TTL,
#1716). The shell routes serve constant bytes (open like ``/health``,
because a browser navigation cannot send a bearer), with the console's
hardening headers. The page renders with ``textContent`` only and shows only
fields the routes already return to the owner, and from those only an
allowlist: masked account labels and counts from the erasure preview (never
the account ids or backup entries), generation numbers, dates, kinds and row
counts from the rollback chain. Not exposed to AI or MCP: every path sits
under the ``/owner/`` prefix that ``capability_policy.json`` restricts.

A token-gated markdown widget (``owner_controls``) places a link to the page
on the advisor app's Settings & Health tab; it is constant text with no data.
The residual risks of :mod:`.owner_console` (shared origin, phishing, password
managers, the ``/import`` cookie path) apply here unchanged.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.responses import RedirectResponse, Response

from .owner_console import SECURITY_HEADERS

PAGE_PATH = "/owner/controls"
SCRIPT_PATH = "/owner/controls/controls.js"
STYLE_PATH = "/owner/controls/controls.css"
LINK_PATH = "/owner/controls/link"
# ``/owner/controls/`` (trailing slash) would resolve the page's relative asset
# and API paths one level too deep; it answers a constant relative redirect to
# the page (#1716). Only this exact form is open: every other path, with or
# without a slash, still meets the token gate.
SLASH_PATH = PAGE_PATH + "/"
SHELL_PATHS = frozenset({PAGE_PATH, SLASH_PATH, SCRIPT_PATH, STYLE_PATH})
WIDGET_ID = "owner_controls"
# Gateway mount of the import-wizard backend (#1488); the session cookie path
# defaults to it too (owner_auth.cookie_path).
GATEWAY_PAGE = "/import" + PAGE_PATH

# The routes the page calls; a test checks each one is registered.
CALLED_ROUTES = (
    ("POST", "/owner/session"),
    ("POST", "/owner/session/end"),
    ("GET", "/connectors/{provider}/status"),
    ("GET", "/connectors/{provider}/lifecycle"),
    ("POST", "/connectors/{provider}/consent"),
    ("POST", "/connectors/{provider}/consent/revoke"),
    ("POST", "/connectors/{provider}/pause"),
    ("POST", "/connectors/{provider}/resume"),
    ("POST", "/connectors/{provider}/disconnect"),
    ("POST", "/connectors/{provider}/reconnect"),
    ("POST", "/connectors/{provider}/erasure/preview"),
    ("POST", "/connectors/{provider}/erasure/confirm"),
    ("GET", "/owner/pointer-rollback/accounts"),
    ("GET", "/owner/pointer-rollback"),
    ("POST", "/owner/pointer-rollback"),
)

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owner controls: Fidelity connection</title>
<link rel="stylesheet" href="controls/controls.css">
</head>
<body>
<main>
<h1>Owner controls</h1>
<p class="note">Fidelity via SnapTrade, read-only. Every action here is local to
OpenBB: none revokes Fidelity access or deletes data held by SnapTrade.</p>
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
<div id="controls" hidden>
<p><button type="button" id="reload">Reload status</button>
<button type="button" id="logout">Sign out</button></p>

<section id="state" aria-labelledby="state-h">
<h2 id="state-h">Connection status</h2>
<table>
<caption>Operational status only</caption>
<tbody id="state-rows"></tbody>
</table>
</section>

<section id="consent" aria-labelledby="consent-h">
<h2 id="consent-h">Consent</h2>
<label for="policy-version">Policy version</label>
<input id="policy-version" type="text" autocomplete="off" maxlength="64">
<label for="resources">Resources (comma separated)</label>
<input id="resources" type="text" autocomplete="off" maxlength="512">
<label for="gate-ref">Gate reference (optional)</label>
<input id="gate-ref" type="text" autocomplete="off" maxlength="128">
<p><button type="button" id="consent-approve">Approve consent</button>
<button type="button" id="consent-revoke">Revoke consent</button></p>
</section>

<section id="sync" aria-labelledby="sync-h">
<h2 id="sync-h">Pause and resume</h2>
<p id="pause-text" class="note"></p>
<p><button type="button" id="pause">Pause sync</button>
<button type="button" id="resume">Resume sync</button></p>
</section>

<section id="disconnect-s" aria-labelledby="disconnect-h">
<h2 id="disconnect-h">Disconnect and reconnect</h2>
<p id="disconnect-text" class="note"></p>
<label for="disconnect-word">Type disconnect to confirm</label>
<input id="disconnect-word" type="text" autocomplete="off" maxlength="16">
<p><button type="button" id="disconnect">Disconnect (local)</button></p>
<label for="secret-ref">Secret reference (needed after a disconnect)</label>
<input id="secret-ref" type="text" autocomplete="off" maxlength="128">
<p><button type="button" id="reconnect">Reconnect</button></p>
</section>

<section id="erasure" aria-labelledby="erasure-h">
<h2 id="erasure-h">Local erasure</h2>
<p class="note">Disconnect first. Preview what would be erased, then confirm
that exact preview within its expiry.</p>
<p><button type="button" id="erase-preview-btn">Preview erasure</button>
<button type="button" id="erase-cancel">Discard preview</button></p>
<ul id="erase-preview"></ul>
<p id="erase-digest"></p>
<label for="erase-word">Type erase to confirm</label>
<input id="erase-word" type="text" autocomplete="off" maxlength="16">
<p><button type="button" id="erase" disabled>Erase (local)</button></p>
</section>

<section id="rollback" aria-labelledby="rollback-h">
<h2 id="rollback-h">Pointer rollback</h2>
<label for="rb-account">Account</label>
<select id="rb-account"><option value="">Choose an account</option></select>
<label for="rb-resource">Resource</label>
<select id="rb-resource"><option value="positions">positions</option>
<option value="balances">balances</option></select>
<p><button type="button" id="rb-load">Load chain</button></p>
<table>
<caption>Generations (no amounts)</caption>
<thead><tr><th scope="col">No.</th><th scope="col">Effective</th>
<th scope="col">Valid as of</th><th scope="col">Published</th>
<th scope="col">Source</th><th scope="col">Receipt</th>
<th scope="col">Completeness</th><th scope="col">Rows</th>
<th scope="col">Suggested</th><th scope="col">Target</th></tr></thead>
<tbody id="rb-rows"></tbody>
</table>
<p id="rb-target"></p>
<label for="rb-reason">Reason</label>
<input id="rb-reason" type="text" autocomplete="off" maxlength="500">
<p><button type="button" id="rb-check">Check rollback (dry run)</button></p>
<p id="rb-result"></p>
<label for="rb-word">Type rollback to confirm</label>
<input id="rb-word" type="text" autocomplete="off" maxlength="16">
<p><button type="button" id="rb-apply" disabled>Roll back</button></p>
</section>
</div>
</main>
<script src="controls/controls.js"></script>
</body>
</html>
"""

STYLE = """body{font:16px/1.4 system-ui,sans-serif;margin:0;padding:1rem;\
background:#fff;color:#111}
main{max-width:70rem;margin:0 auto}
section{margin-top:1.5rem}
label{display:block;margin-top:.75rem}
input,select{font:inherit;padding:.4rem;width:100%;max-width:26rem}
button{font:inherit;padding:.4rem .8rem;margin:.2rem .2rem .2rem 0;cursor:pointer}
button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid \
#0a58ca;outline-offset:2px}
button[disabled]{cursor:not-allowed}
table{border-collapse:collapse;width:100%}
th,td{border:1px solid #888;padding:.4rem;text-align:left;vertical-align:top}
.note{color:#444}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}\
.note{color:#bbb}input,select,button{background:#222;color:#eee;\
border:1px solid #888}}
"""

SCRIPT = r""""use strict";
(function () {
  var BASE = "../";
  var C = "connectors/snaptrade/";
  var ROLLBACK = "owner/pointer-rollback";
  var ACCOUNTS = ROLLBACK + "/accounts";
  var TIMEOUT_MS = 20000;
  var STATUS_FIELDS = ["provider", "read_only_mode", "configured", "connection_state",
    "blocked", "blocked_reason", "policy_epoch", "queued_jobs",
    "last_successful_retrieval_at", "last_publication_at"];
  var GEN_FIELDS = ["generation_no", "effective", "valid_as_of", "published_at",
    "source_kind", "receipt_status", "completeness", "row_count", "suggested"];
  var UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  var token = "";
  var csrf = "";
  var busy = false;
  var erasure = null;   // the shown preview: {sha, token}
  var chain = null;     // the loaded chain: {account_id, resource, effective}
  var target = "";      // chosen to_generation_id
  var checked = "";     // the dry-run-checked request (JSON)
  var $ = function (id) { return document.getElementById(id); };

  function say(text) { $("status").textContent = text; }

  function call(method, path, body, withCsrf) {
    var h = { "Authorization": "Bearer " + token };
    if (body !== null) { h["Content-Type"] = "application/json"; }
    if (withCsrf) { h["X-CSRF-Token"] = csrf; }
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, TIMEOUT_MS);
    return fetch(BASE + path, {
      signal: ctl.signal,
      method: method,
      headers: h,
      body: body === null ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error"
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        return { ok: res.ok, status: res.status, data: data || {} };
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
      ? "No answer within 20 seconds; the action may or may not have happened. "
        + "Reload the status before retrying."
      : "Network error.";
  }

  function fail(res) {
    var d = res.data && typeof res.data.detail === "object" && res.data.detail
      ? res.data.detail : res.data || {};
    var m = typeof d.message === "string" ? d.message : "";
    var r = typeof d.reason === "string" ? d.reason
      : typeof d.blocked_reason === "string" ? d.blocked_reason : "";
    return "Refused (" + res.status + ")" + (m ? ": " + m : "") + (r ? " [" + r + "]" : "");
  }

  function show(v) {
    return v === null || v === undefined || v === "" ? "-" : String(v);
  }

  function clear(el) { while (el.firstChild) { el.removeChild(el.firstChild); } }

  function item(list, text) {
    var li = document.createElement("li");
    li.textContent = text;
    list.appendChild(li);
  }

  function counts(obj) {
    if (!obj || typeof obj !== "object") { return "-"; }
    var keys = Object.keys(obj);
    return keys.length ? keys.map(function (k) { return k + ": " + show(obj[k]); }).join(", ")
      : "none";
  }

  // One owner action at a time; each sends the session cookie and CSRF token.
  function act(label, path, body, done) {
    if (busy) { say("Wait: another action is still running."); return null; }
    busy = true;
    $("controls").setAttribute("aria-busy", "true");
    say(label + " ...");
    return call("POST", path, body, true).then(function (res) {
      if (!res.ok) { say(label + ": " + fail(res)); return false; }
      say(label + ": done.");
      if (done) { done(res.data); }
      return true;
    }).catch(function (err) { say(label + ": " + neterr(err)); return false; })
      .finally(function () {
        busy = false;
        $("controls").removeAttribute("aria-busy");
      });
  }

  // -- status and lifecycle text (read only) ---------------------------------
  function loadStatus() {
    return call("GET", C + "status", null, false).then(function (res) {
      var rows = $("state-rows");
      clear(rows);
      if (!res.ok) { say("Status: " + fail(res)); return; }
      STATUS_FIELDS.forEach(function (k) {
        var tr = document.createElement("tr");
        var th = document.createElement("th");
        th.setAttribute("scope", "row");
        th.textContent = k;
        var td = document.createElement("td");
        td.textContent = show(res.data[k]);
        tr.appendChild(th);
        tr.appendChild(td);
        rows.appendChild(tr);
      });
    }).catch(function (err) { say("Status: " + neterr(err)); });
  }

  function effect(data, key) {
    var v = data && data[key];
    return v && typeof v.effect === "string" ? v.effect : "";
  }

  function loadLifecycle() {
    return call("GET", C + "lifecycle", null, false).then(function (res) {
      if (!res.ok) { return; }
      $("pause-text").textContent = effect(res.data, "pause");
      $("disconnect-text").textContent = effect(res.data, "local_disconnect");
    }).catch(function () {});
  }

  // -- consent, pause, resume, reconnect ------------------------------------
  $("consent-approve").addEventListener("click", function () {
    var version = $("policy-version").value.trim();
    var resources = $("resources").value.split(",").map(function (s) { return s.trim(); })
      .filter(function (s) { return s; });
    if (!version || !resources.length) {
      say("Enter the policy version and at least one resource.");
      return;
    }
    var body = { policy_version: version, resources: resources };
    var gate = $("gate-ref").value.trim();
    if (gate) { body.gate_ref = gate; }
    act("Approve consent", C + "consent", body, loadStatus);
  });
  $("consent-revoke").addEventListener("click", function () {
    act("Revoke consent", C + "consent/revoke", null, loadStatus);
  });
  $("pause").addEventListener("click", function () {
    act("Pause", C + "pause", null, loadStatus);
  });
  $("resume").addEventListener("click", function () {
    act("Resume", C + "resume", null, loadStatus);
  });
  $("reconnect").addEventListener("click", function () {
    var ref = $("secret-ref").value.trim();
    act("Reconnect", C + "reconnect", ref ? { secret_ref: ref } : {}, loadStatus);
  });

  // -- disconnect: effect shown, typed confirmation --------------------------
  $("disconnect").addEventListener("click", function () {
    if ($("disconnect-word").value.trim() !== "disconnect") {
      say("Type disconnect to confirm the local disconnect.");
      $("disconnect-word").focus();
      return;
    }
    act("Disconnect", C + "disconnect", { confirm: "disconnect" }, function (d) {
      $("disconnect-word").value = "";
      say("Disconnected locally. " + show(d.notice));
      loadStatus();
    });
  });

  // -- erasure: preview, then confirm that exact preview ---------------------
  function resetErasure() {
    erasure = null;
    $("erase").disabled = true;
    $("erase-word").value = "";
    clear($("erase-preview"));
    $("erase-digest").textContent = "";
  }

  function renderErasure(d) {
    var p = d.preview || {};
    var list = $("erase-preview");
    clear(list);
    var accounts = Array.isArray(p.accounts) ? p.accounts : [];
    item(list, "Accounts affected: " + accounts.length);
    accounts.forEach(function (a) { item(list, "Account: " + show(a && a.label)); });
    item(list, "Evidence rows: " + counts(p.evidence));
    item(list, "Derived rows: " + counts(p.derived));
    var kept = p.preserved || {};
    item(list, "Preserved: " + show(kept.summary) + " (" + counts(kept.counts) + ")");
    item(list, "Retained: " + show(p.retained));
    var b = p.backups || {};
    item(list, "Backups: " + show(b.policy) + " (rolling " + show(b.rolling_days)
      + " days; " + (Array.isArray(b.entries) ? b.entries.length : 0) + " backup(s))");
    $("erase-digest").textContent = "Preview SHA-256: " + d.preview_sha256
      + ". Expires: " + show(d.expires_at) + ".";
  }

  $("erase-preview-btn").addEventListener("click", function () {
    resetErasure();
    act("Erasure preview", C + "erasure/preview", null, function (d) {
      if (typeof d.preview_sha256 !== "string" || typeof d.confirm_token !== "string") {
        say("Erasure preview: the answer has no digest; nothing to confirm.");
        return;
      }
      renderErasure(d);
      erasure = { sha: d.preview_sha256, token: d.confirm_token };
      $("erase").disabled = false;
      say("Preview ready. Check it, then type erase to confirm this preview.");
    });
  });
  $("erase-cancel").addEventListener("click", function () {
    resetErasure();
    say("Erasure preview discarded.");
  });
  $("erase").addEventListener("click", function () {
    if (!erasure) { say("Preview the erasure first."); return; }
    if ($("erase-word").value.trim() !== "erase") {
      say("Type erase to confirm this preview.");
      $("erase-word").focus();
      return;
    }
    var body = { preview_sha256: erasure.sha, confirm_token: erasure.token,
      confirm: "erase" };
    var run = act("Erase", C + "erasure/confirm", body, function (d) {
      say("Erasure " + show(d.status) + ". " + show(d.notice));
      loadStatus();
    });
    if (run) {
      // the confirm token is single use: a retry needs a fresh preview
      run.then(function (ok) {
        var shown = $("status").textContent;
        resetErasure();
        $("status").textContent = shown;
        return ok;
      });
    }
  });

  // -- pointer rollback: chain, dry run, apply the checked request -----------
  function resetCheck() {
    checked = "";
    $("rb-apply").disabled = true;
    $("rb-result").textContent = "";
  }

  function request() {
    if (!chain || !target) { return null; }
    return { account_id: chain.account_id, resource: chain.resource,
      to_generation_id: target, expected_current_generation_id: chain.effective,
      reason: $("rb-reason").value.trim() };
  }

  function renderChain(data) {
    var rows = $("rb-rows");
    clear(rows);
    var gens = Array.isArray(data.generations) ? data.generations : [];
    gens.forEach(function (g) {
      var tr = document.createElement("tr");
      GEN_FIELDS.forEach(function (k) {
        var td = document.createElement("td");
        td.textContent = show(g[k]);
        tr.appendChild(td);
      });
      var td = document.createElement("td");
      if (!g.effective && typeof g.generation_id === "string") {
        var b = document.createElement("button");
        b.type = "button";
        b.textContent = "Choose";
        b.setAttribute("aria-label", "Choose generation " + show(g.generation_no));
        b.dataset.gen = g.generation_id;
        b.addEventListener("click", function () {
          target = g.generation_id;
          $("rb-target").textContent = "Target: generation " + show(g.generation_no) + ".";
          resetCheck();
        });
        td.appendChild(b);
      }
      tr.appendChild(td);
      rows.appendChild(tr);
    });
    say(gens.length + " generation(s) listed" + (data.rolled_back ? "; rolled back." : "."));
  }

  // -- account picker: the owner's accounts (masked label and id) -----------
  function resetAccounts() {
    var sel = $("rb-account");
    clear(sel);
    var none = document.createElement("option");
    none.value = "";
    none.textContent = "Choose an account";
    sel.appendChild(none);
    sel.value = "";
  }

  function loadAccounts() {
    return call("GET", ACCOUNTS, null, true).then(function (res) {
      resetAccounts();
      if (!res.ok) { say("Accounts: " + fail(res)); return; }
      var rows = Array.isArray(res.data.accounts) ? res.data.accounts : [];
      rows.forEach(function (a) {
        if (!a || typeof a.account_id !== "string" || !UUID.test(a.account_id)
          || typeof a.label !== "string") { return; }
        var o = document.createElement("option");
        o.value = a.account_id;
        o.textContent = (a.label || "-") + " (" + a.account_id + ")";
        $("rb-account").appendChild(o);
      });
    }).catch(function (err) { say("Accounts: " + neterr(err)); });
  }

  function resetChain() {
    chain = null;
    target = "";
    clear($("rb-rows"));
    $("rb-target").textContent = "";
    resetCheck();
  }

  $("rb-load").addEventListener("click", function () {
    var account = $("rb-account").value.trim();
    var resource = $("rb-resource").value;
    resetChain();
    if (!UUID.test(account)) { say("Choose an account first."); return; }
    say("Loading chain ...");
    call("GET", ROLLBACK + "?account_id=" + encodeURIComponent(account)
      + "&resource=" + encodeURIComponent(resource), null, false).then(function (res) {
      if (!res.ok) { say("Chain: " + fail(res)); return; }
      chain = { account_id: account, resource: resource,
        effective: typeof res.data.effective_generation_id === "string"
          ? res.data.effective_generation_id : "" };
      renderChain(res.data);
    }).catch(function (err) { say("Chain: " + neterr(err)); });
  });
  ["rb-account", "rb-resource"].forEach(function (id) {
    $(id).addEventListener("input", resetChain);
    $(id).addEventListener("change", resetChain);
  });
  $("rb-reason").addEventListener("input", resetCheck);

  $("rb-check").addEventListener("click", function () {
    var req = request();
    if (!req) { say("Load the chain and choose a target generation first."); return; }
    if (!req.reason) { say("Give a reason for the rollback."); return; }
    resetCheck();
    var key = JSON.stringify(req);
    act("Rollback check (dry run)", ROLLBACK, Object.assign({ dry_run: true }, req),
      function (d) {
        checked = key;
        $("rb-result").textContent = "Dry run: generation " + show(d.from_generation_no)
          + " to " + show(d.to_generation_no) + " (" + show(d.to_source_kind)
          + "). Type rollback to apply this exact request.";
        $("rb-apply").disabled = false;
      });
  });
  $("rb-apply").addEventListener("click", function () {
    var req = request();
    if (!req || !checked || JSON.stringify(req) !== checked) {
      resetCheck();
      say("Run the dry run again: the request changed or was not checked.");
      return;
    }
    if ($("rb-word").value.trim() !== "rollback") {
      say("Type rollback to confirm.");
      $("rb-word").focus();
      return;
    }
    var run = act("Roll back", ROLLBACK, Object.assign({ dry_run: false }, req),
      function (d) {
        say("Rolled back: generation " + show(d.from_generation_no) + " to "
          + show(d.to_generation_no) + ".");
      });
    if (run) {
      run.then(function () { resetCheck(); $("rb-word").value = ""; });
    }
  });

  // destructive confirms start disabled whatever the markup says
  resetErasure();
  resetCheck();

  // -- session ---------------------------------------------------------------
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
      $("controls").hidden = false;
      say("Signed in.");
      return Promise.all([loadStatus(), loadLifecycle(), loadAccounts()]);
    }).catch(function (err) { token = ""; say(neterr(err)); });
  });

  $("reload").addEventListener("click", function () { loadStatus(); });

  // Sign out only when the server ended the session; otherwise say so and keep
  // the page (and its CSRF token) so the owner can retry.
  var STILL_ACTIVE = " The owner session may still be active until it expires; "
    + "try again.";
  $("logout").addEventListener("click", function () {
    say("Signing out ...");
    call("POST", "owner/session/end", null, true).then(function (res) {
      if (!res.ok) { say("Sign out failed: " + fail(res) + "." + STILL_ACTIVE); return; }
      token = ""; csrf = "";
      resetErasure();
      resetChain();
      resetAccounts();
      clear($("state-rows"));
      $("controls").hidden = true;
      $("login").hidden = false;
      say("Signed out.");
    }).catch(function (err) { say("Sign out failed: " + neterr(err) + STILL_ACTIVE); });
  });
})();
"""

LINK_MARKDOWN = f"""**Owner controls** (owner session required)

Consent, pause and resume, local disconnect and reconnect, local erasure and
pointer rollback for the Fidelity (SnapTrade) connection. These change what
OpenBB may fetch and publish, so they need the owner sign-in and run in a
separate page, not in this widget.

[Open owner controls]({GATEWAY_PAGE})

Disconnect, erasure and rollback each show a preview first and ask you to type
a confirmation word. Nothing here revokes Fidelity access or deletes data held
by SnapTrade.
"""

OWNER_CONTROLS_WIDGETS: dict[str, dict[str, Any]] = {
    WIDGET_ID: {
        "name": "Owner Controls",
        "description": "Link to the owner-session page for consent, pause/resume, "
        "disconnect, erasure and rollback. Constant text; no account data.",
        "category": "Accounts",
        "subCategory": "Connections",
        "type": "markdown",
        "endpoint": LINK_PATH.lstrip("/"),
        "gridData": {"w": 40, "h": 6},
        "disableRetrievalForCopilot": True,
        "params": [],
    }
}


def register(app: FastAPI) -> None:
    """Add the constant shell routes and the token-gated link widget route."""

    def serve(body: str, media_type: str) -> Response:
        return Response(body, media_type=media_type, headers=SECURITY_HEADERS)

    @app.get(PAGE_PATH)
    def controls_page() -> Response:
        return serve(PAGE, "text/html; charset=utf-8")

    @app.get(SCRIPT_PATH)
    def controls_script() -> Response:
        return serve(SCRIPT, "text/javascript; charset=utf-8")

    @app.get(STYLE_PATH)
    def controls_style() -> Response:
        return serve(STYLE, "text/css; charset=utf-8")

    @app.get(SLASH_PATH)
    def controls_slash() -> Response:
        # Constant and relative: under the gateway mount this resolves to
        # /import/owner/controls, directly to /owner/controls.
        return RedirectResponse(
            "../controls", status_code=308, headers=SECURITY_HEADERS
        )

    @app.get(LINK_PATH)
    def controls_link() -> str:
        return LINK_MARKDOWN

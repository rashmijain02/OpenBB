// node --test deploy/docker/workspace-patches/tests/appReuse.test.mjs
//
// Reuse rules for opening an advisor app (Gitea openbb-feedback#2): the app
// switcher and createCustomTemplateTab (0004-reuse-app-dashboard.patch) open
// the newest current-layout dashboard of an app and create one only when
// none exists. Node >= 22.18 loads the .ts module by stripping its types.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import {
  applyMigration,
  appSlug,
  dashboardFingerprint,
  fnv1a32,
  layoutStatus,
  planMigration,
  templateFingerprint,
  dashboardTabs,
  isFromApp,
  newestAppDashboard,
  reusableTemplateDashboard,
  switchTarget,
  templateTabs,
} from "../overlay/src/advisor/appReuse.ts";

const SOURCE = "0f7519f8-474d-5827-b254-95f48c33cd94";
const PFA = "Personal Financial Advisor";
const TEMPLATE = { name: PFA, tabs: { overview: {}, accounts: {}, tax: {} } };
const TEMPLATE_ID = `custom-${SOURCE}-personal-financial-advisor`;

function dash(index, { created, tabs, templateId = TEMPLATE_ID, name = PFA, currentTab } = {}) {
  return {
    index,
    isFolder: false,
    created_date: created,
    data: {
      name,
      templateId,
      currentTab,
      widgets: [{ i: "navigation_bar", storage: { tabs: tabs.map((id) => ({ id })) } }],
    },
  };
}

// The live state the owner reported: one older layout and three copies.
const ITEMS = {
  root: { index: "root", isFolder: true, children: ["old", "c2", "c3", "c4", "ti"] },
  old: dash("old", { created: "2026-12-03T22:11:52Z", tabs: ["overview", "accounts", "tax", "pfa-adv-x"] }),
  c2: dash("c2", { created: "2026-12-04T06:53:45Z", tabs: ["tax", "overview", "accounts"], name: `${PFA} (2)` }),
  c4: dash("c4", { created: "2026-12-04T07:16:27Z", tabs: ["accounts", "overview", "tax"], name: `${PFA} (4)`, currentTab: "tax" }),
  c3: dash("c3", { created: "2026-12-04T07:15:39Z", tabs: ["overview", "tax", "accounts"], name: `${PFA} (3)` }),
  ti: dash("ti", {
    created: "2026-12-05T00:00:00Z",
    tabs: ["overview", "accounts", "tax"],
    templateId: `custom-${SOURCE}-trading-intelligence`,
    name: "Trading Intelligence",
  }),
};

describe("app dashboard reuse", () => {
  it("matches Workspace's slugify and the template id suffix", () => {
    assert.equal(appSlug(PFA), "personal-financial-advisor");
    assert.equal(isFromApp(ITEMS.c2, PFA), true);
    assert.equal(isFromApp(ITEMS.ti, PFA), false);
    assert.equal(isFromApp({ data: { templateId: "personal-financial-advisor" } }, PFA), false);
  });

  it("compares tab sets independent of order", () => {
    assert.equal(dashboardTabs(ITEMS.c2), templateTabs(TEMPLATE));
    assert.notEqual(dashboardTabs(ITEMS.old), templateTabs(TEMPLATE));
  });

  it("picks the newest dashboard with the current layout, never the older layout", () => {
    assert.equal(newestAppDashboard(ITEMS, PFA, templateTabs(TEMPLATE)), "c4");
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.equal(newestAppDashboard(onlyOld, PFA, templateTabs(TEMPLATE)), undefined);
  });

  it("switcher opens the existing dashboard on every click and never creates a copy", () => {
    for (let click = 0; click < 3; click++) {
      assert.deepEqual(switchTarget(ITEMS, PFA, TEMPLATE), { kind: "open", index: "c4" });
    }
  });

  it("switcher creates only when the app has no current-layout dashboard", () => {
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.deepEqual(switchTarget(onlyOld, PFA, TEMPLATE), { kind: "create" });
    assert.deepEqual(switchTarget(onlyOld, "Portfolio Manager", undefined), { kind: "apps" });
  });

  it("switcher waits while dashboards load or a create is in flight", () => {
    assert.deepEqual(switchTarget(undefined, PFA, TEMPLATE), { kind: "wait" });
    assert.deepEqual(switchTarget({}, PFA, TEMPLATE), { kind: "wait" });
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.deepEqual(switchTarget(onlyOld, PFA, TEMPLATE, true), { kind: "wait" });
  });

  it("Apps page (createCustomTemplateTab auto) reuses the exact template's newest current dashboard", () => {
    assert.deepEqual(reusableTemplateDashboard(ITEMS, TEMPLATE_ID, TEMPLATE), {
      index: "c4",
      navigateTo: "/app/c4?tab=tax",
    });
    // Another backend's template with the same app name is a different template.
    assert.equal(reusableTemplateDashboard(ITEMS, "custom-other-personal-financial-advisor", TEMPLATE), undefined);
    // A template whose layout changed: nothing current to reuse, so create.
    const changed = { ...TEMPLATE, tabs: { ...TEMPLATE.tabs, plans: {} } };
    assert.equal(reusableTemplateDashboard(ITEMS, TEMPLATE_ID, changed), undefined);
  });

  it("orders by server creation time, falling back to lastUpdated for unsynced items", () => {
    const fresh = dash("fresh", { tabs: ["overview", "accounts", "tax"] });
    fresh.data.lastUpdated = Date.parse("2026-12-06T00:00:00Z");
    assert.equal(newestAppDashboard({ ...ITEMS, fresh }, PFA, templateTabs(TEMPLATE)), "fresh");
  });
});

// #1533: saved dashboards kept retired mock widgets after a template upgrade
// that did not change any tab id (Trading Intelligence / Market Overview).
const MANIFEST = JSON.parse(
  readFileSync(new URL("../overlay/src/advisor/layoutManifest.json", import.meta.url), "utf8"),
);
const TI = "Trading Intelligence";
const TI_ID = `custom-${SOURCE}-trading-intelligence`;
const HOST = "https://lanhost.example";
const HEAT = "fmp_cached_sector_performance_snapshot_fmp_cached_obb";
const BREADTH = "fmp_cached_market_breadth_custom_obb";
const REGIME = "regime_history_fmp_cached_obb";
const TI_TEMPLATE = {
  name: TI,
  tabs: {
    "ti-market": { id: "ti-market", layout: [{ i: HEAT }, { i: BREADTH }, { i: REGIME }, { i: "tt_votes" }] },
    "ti-backtest": { id: "ti-backtest", layout: [{ i: REGIME }, { i: "bt_nautilus" }] },
  },
};

function url(prefix, id) {
  return `${HOST}/${prefix}/w/${id}`;
}

function saved(id, widgetId, prefix, innerTab = "ti-market", extra = {}) {
  return { id, widgetId, innerTab, endpoint: { url: url(prefix, widgetId), method: "GET" }, ...extra };
}

function tiDash(index, widgets, created = "2026-12-10T00:00:00Z") {
  return {
    index,
    created_date: created,
    data: {
      name: TI,
      templateId: TI_ID,
      widgets: [
        { id: "nav", widgetId: "navigation_bar", storage: { tabs: [{ id: "ti-market" }, { id: "ti-backtest" }] } },
        ...widgets,
      ],
    },
  };
}

// The 2026-12-15 audit state: old mock ids under the unchanged tabs, plus a
// widget the user added from another backend and one moved to another tab.
const STALE = tiDash("stale", [
  saved("u1", "ti_mkt_heat", "advisor-demo"),
  saved("u2", "ti_mkt_breadth", "advisor-demo"),
  saved("u3", "ti_mkt_regime", "advisor-demo"),
  saved("u4", "tt_votes", "advisor-demo", "ti-backtest", { storage: { params: { n: 5 } } }),
  saved("u5", "bt_regime", "advisor-demo", "ti-backtest"),
  saved("u6", "bt_nautilus", "advisor-demo", "ti-backtest"),
  saved("u7", "ti_gone_mock", "advisor-demo", "ti-backtest"),
  saved("mine", "equity_price_historical_fmp_obb", "openbb", "ti-market", { name: "My chart" }),
]);

function build(widgetId, prefix) {
  return { widgetId, endpoint: { url: url(prefix, widgetId), method: "GET" }, name: `real ${widgetId}` };
}

describe("widget fingerprint and migration (#1533)", () => {
  it("hashes like apps.fnv1a32 (FNV-1a 32-bit vectors)", () => {
    assert.equal(fnv1a32(""), "811c9dc5");
    assert.equal(fnv1a32("a"), "e40c292c");
    assert.equal(fnv1a32("foobar"), "bf9cf968");
  });

  it("detects a dashboard with the same tab ids but replaced widget ids", () => {
    assert.equal(dashboardTabs(STALE), templateTabs(TI_TEMPLATE), "tabs alone look current");
    assert.notEqual(dashboardFingerprint(STALE, MANIFEST), templateFingerprint(TI_TEMPLATE, MANIFEST));
    assert.equal(layoutStatus(STALE, TI_TEMPLATE, MANIFEST), "widgets");
    // The real switchTarget no longer opens it as if it were current.
    assert.deepEqual(switchTarget({ stale: STALE }, TI, TI_TEMPLATE, false, MANIFEST), {
      kind: "open",
      index: "stale",
      outdated: true,
    });
  });

  it("prefers a current dashboard over a newer stale one", () => {
    const plan = planMigration(STALE, MANIFEST);
    const fixed = tiDash("fixed", applyMigration(STALE.data.widgets.slice(1), plan, build), "2026-12-01T00:00:00Z");
    const newerStale = { ...STALE, created_date: "2026-12-14T00:00:00Z" };
    assert.deepEqual(switchTarget({ fixed, stale: newerStale }, TI, TI_TEMPLATE, false, MANIFEST), {
      kind: "open",
      index: "fixed",
    });
  });

  it("migration rebinds retired ids, drops obsolete ones and keeps user widgets", () => {
    const plan = planMigration(STALE, MANIFEST);
    const after = applyMigration(STALE.data.widgets, plan, build);
    const byId = Object.fromEntries(after.map((w) => [w.id, w]));
    assert.equal(byId.u1.widgetId, HEAT);
    assert.equal(byId.u2.widgetId, BREADTH);
    assert.equal(byId.u3.widgetId, REGIME);
    // Same id moved to another backend: rebound, its saved params kept.
    assert.equal(byId.u4.endpoint.url, url("intel", "tt_votes"));
    assert.deepEqual(byId.u4.storage, { params: { n: 5 } });
    assert.equal(byId.u4.innerTab, "ti-backtest", "the user's tab is kept");
    // bt_regime -> regime history: ti-market already holds one, but the
    // backtest tab gets its own instance.
    assert.equal(byId.u5.widgetId, REGIME);
    assert.equal(byId.u5.innerTab, "ti-backtest");
    assert.ok(!byId.u7, "a widget advisor-demo no longer serves is dropped");
    assert.equal(byId.u6.endpoint.url, url("advisor-demo", "bt_nautilus"), "still served: kept");
    assert.deepEqual(byId.mine, STALE.data.widgets.find((w) => w.id === "mine"), "user widget untouched");
    assert.ok(byId.nav, "navigation kept");
    const migrated = { ...STALE, data: { ...STALE.data, widgets: after } };
    assert.equal(layoutStatus(migrated, TI_TEMPLATE, MANIFEST), "current");
    assert.deepEqual(planMigration(migrated, MANIFEST), { rebind: [], drop: [] }, "idempotent");
  });

  it("a migrated dashboard calls no removed /advisor-demo/w/ ids", () => {
    const after = applyMigration(STALE.data.widgets, planMigration(STALE, MANIFEST), build);
    const served = new Set(
      Object.entries(MANIFEST.widgets)
        .filter(([, prefix]) => prefix === MANIFEST.ownPrefix)
        .map(([id]) => id),
    );
    for (const w of after) {
      const m = /\/advisor-demo\/w\/([^/?#]+)/.exec(w?.endpoint?.url ?? "");
      if (m) assert.ok(served.has(m[1]), `removed id still called: ${m[1]}`);
      assert.ok(!(w.widgetId in MANIFEST.replaced), `retired id kept: ${w.widgetId}`);
    }
  });

  it("does not flag a dashboard that only has user edits", () => {
    const current = tiDash("cur", [
      saved("a", HEAT, "openbb"),
      saved("b", BREADTH, "openbb"),
      saved("mine", "equity_price_historical_fmp_obb", "openbb"),
    ]);
    assert.equal(layoutStatus(current, TI_TEMPLATE, MANIFEST), "current");
    assert.deepEqual(switchTarget({ cur: current }, TI, TI_TEMPLATE, false, MANIFEST), {
      kind: "open",
      index: "cur",
    });
  });

  it("drops a retired id whose replacement the dashboard already holds", () => {
    const dup = tiDash("dup", [saved("a", HEAT, "openbb"), saved("b", "ti_mkt_heat", "advisor-demo")]);
    assert.deepEqual(planMigration(dup, MANIFEST), { rebind: [], drop: ["b"] });
  });
});

// #1533 review: a rebind must not take over widgets of other connections or
// instances, must keep what the user edited and must join the template's
// parameter groups.
describe("migration keeps user widgets and edits (#1533 review)", () => {
  const edited = (id, widgetId, prefix, extra = {}) =>
    saved(id, widgetId, prefix, "ti-market", {
      name: "My renamed card",
      title: "My title",
      params: [{ paramName: "n", value: 7 }],
      storage: { params: { n: 7 } },
      ...extra,
    });
  const buildWithParams = (widgetId, prefix) => ({
    ...build(widgetId, prefix),
    title: `real ${widgetId}`,
    params: [
      { paramName: "n", value: 3, label: "N" },
      { paramName: "as_of", value: "2026-12-15", label: "As of" },
    ],
  });

  it("leaves a placed id from a second connection or another instance untouched", () => {
    const other = edited("o1", "tt_votes", "partner-api");
    const elsewhere = {
      ...edited("o2", "tt_votes", "advisor-demo"),
      endpoint: { url: `https://other.example/advisor-demo/w/tt_votes`, method: "GET" },
    };
    const direct = {
      ...edited("o3", "tt_votes", "x"),
      endpoint: { url: "http://10.0.0.5:8010/w/tt_votes", method: "GET" },
    };
    const dash = tiDash("o", [other, elsewhere, direct]);
    const manifest = { ...MANIFEST, origins: [HOST] };
    const plan = planMigration(dash, manifest);
    assert.deepEqual(plan, { rebind: [], drop: [] });
    const after = applyMigration(dash.data.widgets, plan, buildWithParams);
    assert.deepEqual(after, dash.data.widgets, "every widget untouched");
  });

  it("an own-gateway widget with an unchanged id keeps its edited title and params", () => {
    const mine = edited("m1", "tt_votes", "advisor-demo");
    const dash = tiDash("m", [mine]);
    const plan = planMigration(dash, { ...MANIFEST, origins: [HOST] });
    assert.equal(plan.rebind.length, 1, "own mock moved to intel is rebound");
    const [w] = applyMigration(dash.data.widgets.slice(1), plan, buildWithParams);
    assert.equal(w.endpoint.url, url("intel", "tt_votes"), "rebound to the current backend");
    assert.equal(w.name, "My renamed card");
    assert.equal(w.title, "My title");
    assert.deepEqual(w.storage, { params: { n: 7 } });
    assert.equal(w.params.find((p) => p.paramName === "n").value, 7, "edited value kept");
    assert.equal(w.params.find((p) => p.paramName === "n").label, "N", "current definition");
    assert.ok(w.params.some((p) => p.paramName === "as_of"), "new params added");
  });

  it("a rebound widget joins the template's parameter group (header as_of)", () => {
    const template = {
      ...TI_TEMPLATE,
      tabs: {
        ...TI_TEMPLATE.tabs,
        "ti-market": {
          id: "ti-market",
          layout: [{ i: HEAT }, { i: BREADTH, groups: ["Group 2"] }, { i: REGIME, groups: ["Group 2"] }],
        },
      },
    };
    const groups = [{ id: "g-asof", name: "Group 2", type: "param", groupById: "as_of", value: "2026-12-15" }];
    const widgets = [saved("u2", "ti_mkt_breadth", "advisor-demo"), saved("u3", "ti_mkt_regime", "advisor-demo")];
    const plan = planMigration(tiDash("g", widgets), MANIFEST);
    const after = applyMigration(widgets, plan, buildWithParams, { template, groups });
    for (const w of after) assert.deepEqual(w.paramGroups, { as_of: "g-asof" }, w.widgetId);
  });
});

// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// Which saved dashboard opening an app should reuse (Gitea openbb-feedback#2).
//
// Workspace's Apps page creates a NEW dashboard for an app ("<App> (N)")
// whenever every saved dashboard of that app has been changed, and the
// advisor context header changes a dashboard as soon as it sets its
// parameters. So each open from the Apps page, the app switcher or an
// "open app" link left one more copy in the sidebar. Opening an app now
// reuses the newest saved dashboard made from that app's template whose
// tabs match the template's CURRENT tabs; a new dashboard is created only
// when none exists. A dashboard made from an older layout is never reused.
//
// Pure functions only (no imports), so node's test runner can load this
// file directly: deploy/docker/workspace-patches/tests/appReuse.test.mjs.

export type DashItem = {
  index?: string;
  isFolder?: boolean;
  created_date?: string;
  updated_date?: string;
  data?: {
    name?: string;
    templateId?: string;
    currentTab?: string;
    lastUpdated?: number;
    widgets?: any[];
  };
};

/** Workspace's `slugify` (src/lib/utils/utils.ts) for an app name. */
export function appSlug(name: string): string {
  return String(name ?? "")
    .toLowerCase()
    .trim()
    .replace(/\s/g, "-")
    .replace(/\n/g, "-")
    .replace(/[^\w-]+/g, "");
}

/** True when a dashboard was created from the named app's template (any backend). */
export function isFromApp(item: DashItem | undefined, appName: string): boolean {
  const templateId = item?.data?.templateId;
  return (
    typeof templateId === "string" &&
    templateId.startsWith("custom-") &&
    templateId.endsWith(`-${appSlug(appName)}`)
  );
}

/** Sorted tab ids a saved dashboard holds (navigation widget storage). */
export function dashboardTabs(item: DashItem | undefined): string {
  const ids = new Set<string>();
  for (const w of item?.data?.widgets ?? []) {
    for (const t of w?.storage?.tabs ?? []) if (t?.id) ids.add(String(t.id));
  }
  return [...ids].sort().join("|");
}

/** Sorted tab ids of an app template from apps.json. */
export function templateTabs(template: any): string {
  return Object.keys(template?.tabs ?? {}).sort().join("|");
}

/** Sort key: server creation time, else the client's last-update stamp. */
function age(item: DashItem): string {
  if (item.created_date) return String(item.created_date);
  const stamp = item.data?.lastUpdated;
  return typeof stamp === "number" && Number.isFinite(stamp) ? new Date(stamp).toISOString() : "";
}

/**
 * Index of the newest saved dashboard for which `matches` holds and whose
 * tabs equal `wanted` (when given), or undefined when there is none.
 */
export function newestDashboard(
  items: Record<string, DashItem> | undefined,
  matches: (item: DashItem) => boolean,
  wanted?: string,
): string | undefined {
  const hits = Object.values(items ?? {}).filter(
    (it) =>
      !!it &&
      !it.isFolder &&
      !!it.index &&
      !!it.data &&
      matches(it) &&
      (wanted === undefined || dashboardTabs(it) === wanted),
  );
  hits.sort((a, b) => age(b).localeCompare(age(a)));
  return hits[0]?.index;
}

/** Newest dashboard of a named advisor app with the given tabs (the switcher). */
export function newestAppDashboard(
  items: Record<string, DashItem> | undefined,
  appName: string,
  wanted?: string,
): string | undefined {
  return newestDashboard(items, (it) => isFromApp(it, appName), wanted);
}

/**
 * What the app switcher does for a click on `appName`:
 * - "open" the newest dashboard of the app holding the template's current
 *   tabs (any dashboard of the app when the template is not connected);
 *   with the layout `manifest`, a dashboard whose widgets are current is
 *   preferred, and one that still holds retired or moved widgets (#1533) is
 *   opened with `outdated: true` so the header offers to migrate it;
 * - "create" one from the template only when the app has none;
 * - "apps" (the Apps page) when the app has none and its backend is not
 *   connected;
 * - "wait" while the saved dashboards have not loaded yet or a create for
 *   this app is still in flight, so a click never makes a duplicate.
 */
export function switchTarget(
  items: Record<string, DashItem> | undefined,
  appName: string,
  template: any | undefined,
  creating = false,
  manifest?: LayoutManifest,
):
  | { kind: "open"; index: string; outdated?: true }
  | { kind: "create" }
  | { kind: "apps" }
  | { kind: "wait" } {
  if (creating || !items || Object.keys(items).length === 0) return { kind: "wait" };
  const wanted = template ? templateTabs(template) : undefined;
  if (template && manifest) {
    const current = newestDashboard(
      items,
      (it) => isFromApp(it, appName) && layoutStatus(it, template, manifest) === "current",
      wanted,
    );
    if (current) return { kind: "open", index: current };
  }
  const index = newestAppDashboard(items, appName, wanted);
  if (index) {
    if (template && manifest && layoutStatus(items[index], template, manifest) !== "current") {
      return { kind: "open", index, outdated: true };
    }
    return { kind: "open", index };
  }
  return template ? { kind: "create" } : { kind: "apps" };
}

/**
 * The dashboard `createCustomTemplateTab` should open instead of creating
 * one, for an exact template id ("custom-<source>-<slug>"): the newest
 * dashboard made from it that holds the template's current tabs.
 */
export function reusableTemplateDashboard(
  items: Record<string, DashItem> | undefined,
  templateId: string,
  template: any,
): { index: string; navigateTo: string } | undefined {
  const index = newestDashboard(
    items,
    (it) => it.data?.templateId === templateId,
    templateTabs(template),
  );
  if (!index) return undefined;
  const tab = items?.[index]?.data?.currentTab;
  return { index, navigateTo: `/app/${index}${tab ? `?tab=${encodeURIComponent(tab)}` : ""}` };
}

// --- Widget-level layout fingerprint and migration (#1533) -----------------
// Tab ids alone miss a template upgrade that swaps widgets under unchanged
// tabs (saved Market Overview dashboards kept the retired ti_mkt_* mocks).
// layoutManifest.json (generated by advisor_demo.apps.layout_manifest)
// gives the gateway prefix of the backend serving each placed widget id and
// the historical retired id -> replacement table. A template's fingerprint
// covers its tab ids and every placed `widgetId@prefix`; a saved dashboard's
// covers its tabs and the widgets the templates manage. seed_workspace.py
// implements the same rules.

export type LayoutManifest = {
  ownPrefix: string;
  replaced: Record<string, string | null>;
  widgets: Record<string, string>;
  fingerprints?: Record<string, string>;
};

const NAV_BAR = "navigation_bar";

/** FNV-1a 32-bit hash of the UTF-8 text, as 8 hex digits (apps.fnv1a32). */
export function fnv1a32(text: string): string {
  let h = 0x811c9dc5;
  for (const byte of new TextEncoder().encode(text)) {
    h ^= byte;
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h.toString(16).padStart(8, "0");
}

/** Fingerprint of a set of layout entries (order independent). */
export function layoutFingerprint(entries: Iterable<string>): string {
  return fnv1a32([...new Set(entries)].sort().join("\n"));
}

/** Fingerprint of an apps.json template (apps.template_fingerprint). */
export function templateFingerprint(template: any, manifest: LayoutManifest): string {
  const entries: string[] = [];
  for (const [tabId, tab] of Object.entries<any>(template?.tabs ?? {})) {
    entries.push(`tab:${tabId}`);
    for (const item of tab?.layout ?? []) {
      const id = String(item?.i ?? "");
      if (id && id !== NAV_BAR) {
        entries.push(`w:${id}@${manifest.widgets[id] ?? manifest.ownPrefix}`);
      }
    }
  }
  return layoutFingerprint(entries);
}

/** Gateway prefix of a saved widget: the first path segment of its URL. */
export function widgetPrefix(widget: any): string {
  const url = widget?.endpoint?.url;
  if (typeof url !== "string" || !url) return "";
  const path = url.replace(/^[a-z][a-z0-9+.-]*:\/\/[^/]*/i, "");
  return path.split(/[/?#]/).filter(Boolean)[0] ?? "";
}

function managed(widget: any, manifest: LayoutManifest): boolean {
  const id = widget?.widgetId;
  if (typeof id !== "string" || !id || id === NAV_BAR) return false;
  return (
    id in manifest.widgets || id in manifest.replaced || widgetPrefix(widget) === manifest.ownPrefix
  );
}

/** Fingerprint of a saved dashboard: its tabs and the template-managed widgets. */
export function dashboardFingerprint(item: DashItem | undefined, manifest: LayoutManifest): string {
  const entries: string[] = [];
  const tabs = dashboardTabs(item);
  if (tabs) for (const t of tabs.split("|")) entries.push(`tab:${t}`);
  for (const w of item?.data?.widgets ?? []) {
    if (managed(w, manifest)) entries.push(`w:${w.widgetId}@${widgetPrefix(w)}`);
  }
  return layoutFingerprint(entries);
}

export type Rebind = { id: string; from: string; to: string; prefix: string; sameId: boolean };
export type MigrationPlan = { rebind: Rebind[]; drop: string[] };

/**
 * What migrating a saved dashboard changes, by saved widget instance id:
 * - a retired id is rebound to its replacement, or dropped when it has none
 *   or the same tab already holds the replacement;
 * - a placed id saved against another backend is rebound to the backend the
 *   template uses now (same id);
 * - any other widget this backend served that it no longer serves is dropped
 *   (its `/advisor-demo/w/<id>` route is gone);
 * - everything else (user-added widgets, positions, sizes, tabs) is kept.
 */
export function planMigration(item: DashItem | undefined, manifest: LayoutManifest): MigrationPlan {
  const widgets = item?.data?.widgets ?? [];
  const plan: MigrationPlan = { rebind: [], drop: [] };
  const held = new Set<string>();
  for (const w of widgets) {
    const id = w?.widgetId;
    if (typeof id === "string" && manifest.widgets[id] === widgetPrefix(w)) {
      held.add(`${w?.innerTab ?? ""}|${id}`);
    }
  }
  for (const w of widgets) {
    const id = w?.widgetId;
    if (typeof id !== "string" || !id || id === NAV_BAR || !w?.id) continue;
    const prefix = widgetPrefix(w);
    if (id in manifest.replaced) {
      const to = manifest.replaced[id];
      const key = `${w?.innerTab ?? ""}|${to}`;
      if (!to || !(to in manifest.widgets) || held.has(key)) {
        plan.drop.push(String(w.id));
      } else {
        held.add(key);
        plan.rebind.push({ id: String(w.id), from: id, to, prefix: manifest.widgets[to], sameId: false });
      }
    } else if (id in manifest.widgets) {
      if (prefix !== manifest.widgets[id]) {
        plan.rebind.push({ id: String(w.id), from: id, to: id, prefix: manifest.widgets[id], sameId: true });
      }
    } else if (prefix === manifest.ownPrefix) {
      plan.drop.push(String(w.id));
    }
  }
  return plan;
}

/**
 * The saved widgets after a migration. `build(widgetId, prefix)` returns the
 * current definition of a widget from the backend with that prefix
 * (Workspace's createSourceWidget); a rebind it cannot build is kept as is.
 * A rebound widget keeps its instance id (so its grid position), tab and
 * parameter-group links; its saved params are kept only for the same id.
 */
export function applyMigration(
  widgets: any[],
  plan: MigrationPlan,
  build: (widgetId: string, prefix: string) => any | undefined,
): any[] {
  const drop = new Set(plan.drop);
  const rebind = new Map(plan.rebind.map((r) => [r.id, r]));
  const out: any[] = [];
  for (const w of widgets ?? []) {
    if (drop.has(String(w?.id))) continue;
    const r = rebind.get(String(w?.id));
    const fresh = r ? build(r.to, r.prefix) : undefined;
    if (!r || !fresh) {
      out.push(w);
      continue;
    }
    out.push({
      ...fresh,
      id: w.id,
      innerTab: w.innerTab,
      ...(w.paramGroups && { paramGroups: w.paramGroups }),
      ...(w.groupId && { groupId: w.groupId }),
      ...(r.sameId && w.storage && { storage: w.storage }),
    });
  }
  return out;
}

/**
 * "tabs" when the saved tab set differs from the template's (open or create
 * the current layout), "widgets" when the tabs match but the dashboard still
 * holds retired or moved widgets (offer to migrate), else "current". A
 * dashboard that differs only by user-added or removed widgets is current.
 */
export function layoutStatus(
  item: DashItem | undefined,
  template: any,
  manifest: LayoutManifest,
): "current" | "tabs" | "widgets" {
  if (dashboardTabs(item) !== templateTabs(template)) return "tabs";
  if (dashboardFingerprint(item, manifest) === templateFingerprint(template, manifest)) {
    return "current";
  }
  const plan = planMigration(item, manifest);
  return plan.rebind.length || plan.drop.length ? "widgets" : "current";
}

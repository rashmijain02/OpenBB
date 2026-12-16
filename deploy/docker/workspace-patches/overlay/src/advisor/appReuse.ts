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
  /** Earlier gateway prefixes of a backend, by its current prefix. */
  previousPrefixes?: Record<string, string[]>;
  fingerprints?: Record<string, string>;
  /**
   * Set at runtime, not in the file: the origins of this deployment's
   * connected backends. A saved widget whose absolute URL has another origin
   * belongs to another instance and is never migrated.
   */
  origins?: string[];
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

/** Lower-cased origin of a saved widget's absolute URL ("" when relative). */
export function widgetOrigin(widget: any): string {
  const url = widget?.endpoint?.url;
  const m = typeof url === "string" ? /^[a-z][a-z0-9+.-]*:\/\/[^/?#]*/i.exec(url) : null;
  return m ? m[0].toLowerCase() : "";
}

/** Whether a saved widget was served by another instance (see `origins`). */
function foreign(widget: any, manifest: LayoutManifest): boolean {
  const origin = widgetOrigin(widget);
  if (!origin || !manifest.origins) return false;
  return !manifest.origins.some((o) => o.replace(/\/+$/, "").toLowerCase() === origin);
}

/** Gateway prefixes of this deployment's backends, current and earlier. */
function knownPrefixes(manifest: LayoutManifest): Set<string> {
  const known = new Set<string>([manifest.ownPrefix, ...Object.values(manifest.widgets)]);
  for (const [current, earlier] of Object.entries(manifest.previousPrefixes ?? {})) {
    known.add(current);
    for (const p of earlier ?? []) known.add(p);
  }
  return known;
}

/**
 * Whether a placed id saved under `prefix` may be rebound to the backend at
 * `target`: only from this backend's own (mock) prefix or the target
 * backend's earlier gateway prefix. Another connection's widget with the same
 * id is the user's and is kept.
 */
function rebindable(prefix: string, target: string, manifest: LayoutManifest): boolean {
  return prefix === manifest.ownPrefix || (manifest.previousPrefixes?.[target] ?? []).includes(prefix);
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
 * - a retired id saved from one of this deployment's backends is rebound to
 *   its replacement, or dropped when it has none or the same tab already
 *   holds the replacement;
 * - a placed id saved under this backend's own prefix (a mock since moved)
 *   or the target backend's earlier gateway prefix is rebound to the backend
 *   the template uses now (same id);
 * - any other widget this backend served that it no longer serves is dropped
 *   (its `/advisor-demo/w/<id>` route is gone);
 * - everything else is kept untouched: widgets from other connections,
 *   direct URLs or other instances (`manifest.origins`), user-added widgets,
 *   positions, sizes and tabs.
 */
export function planMigration(item: DashItem | undefined, manifest: LayoutManifest): MigrationPlan {
  const widgets = item?.data?.widgets ?? [];
  const plan: MigrationPlan = { rebind: [], drop: [] };
  const held = new Set<string>();
  const known = knownPrefixes(manifest);
  for (const w of widgets) {
    const id = w?.widgetId;
    if (typeof id === "string" && manifest.widgets[id] === widgetPrefix(w)) {
      held.add(`${w?.innerTab ?? ""}|${id}`);
    }
  }
  for (const w of widgets) {
    const id = w?.widgetId;
    if (typeof id !== "string" || !id || id === NAV_BAR || !w?.id) continue;
    if (foreign(w, manifest)) continue;
    const prefix = widgetPrefix(w);
    if (id in manifest.replaced) {
      if (!known.has(prefix)) continue;
      const to = manifest.replaced[id];
      const key = `${w?.innerTab ?? ""}|${to}`;
      if (!to || !(to in manifest.widgets) || held.has(key)) {
        plan.drop.push(String(w.id));
      } else {
        held.add(key);
        plan.rebind.push({ id: String(w.id), from: id, to, prefix: manifest.widgets[to], sameId: false });
      }
    } else if (id in manifest.widgets) {
      if (prefix !== manifest.widgets[id] && rebindable(prefix, manifest.widgets[id], manifest)) {
        plan.rebind.push({ id: String(w.id), from: id, to: id, prefix: manifest.widgets[id], sameId: true });
      }
    } else if (prefix === manifest.ownPrefix) {
      plan.drop.push(String(w.id));
    }
  }
  return plan;
}

/** A saved dashboard group (Workspace `data.groups`). */
export type DashGroup = { id: string; name?: string; type?: string; groupById?: string };

/**
 * The template's parameter groups for widget `widgetId` on `tab` (by group
 * name, as createCustomTemplateTab links them), as the dashboard's saved
 * groups: `paramGroups` for param/endpoint groups and `groupId` for ticker.
 */
export function templateGroupLinks(
  template: any,
  groups: DashGroup[] | undefined,
  widgetId: string,
  tab: string | undefined,
): { paramGroups: Record<string, string>; groupId?: string } {
  const links: { paramGroups: Record<string, string>; groupId?: string } = { paramGroups: {} };
  const tabs = Object.values<any>(template?.tabs ?? {});
  const placed =
    (template?.tabs?.[tab ?? ""]?.layout ?? []).find((l: any) => l?.i === widgetId) ??
    tabs.flatMap((t) => t?.layout ?? []).find((l: any) => l?.i === widgetId);
  for (const name of placed?.groups ?? []) {
    const g = (groups ?? []).find((x) => x?.name === name && x?.id);
    if (!g) continue;
    if (g.type === "ticker") links.groupId = g.id;
    else if (g.groupById) links.paramGroups[g.groupById] = g.id;
  }
  return links;
}

/** The current param definitions with the saved widget's values kept. */
function keptParams(fresh: any[] | undefined, saved: any[] | undefined): any[] | undefined {
  if (!Array.isArray(fresh)) return fresh;
  const old = new Map(
    (Array.isArray(saved) ? saved : []).filter((p) => p?.paramName).map((p) => [p.paramName, p]),
  );
  return fresh.map((p) => {
    const o = old.get(p?.paramName);
    return o && "value" in o ? { ...p, value: o.value } : p;
  });
}

/**
 * The saved widgets after a migration. `build(widgetId, prefix)` returns the
 * current definition of a widget from the backend with that prefix
 * (Workspace's createSourceWidget, which normalises params such as
 * `$currentDate`); a rebind it cannot build is kept as is. A rebound widget
 * keeps its instance id (so its grid position), tab and parameter-group
 * links, and joins the groups the `template` gives its new id (by name,
 * among the dashboard's saved `groups`). When the id is unchanged it also
 * keeps what the user edited: its name, title, saved param values and
 * storage. Every widget not in the plan is returned as the same object.
 */
export function applyMigration(
  widgets: any[],
  plan: MigrationPlan,
  build: (widgetId: string, prefix: string) => any | undefined,
  context?: { template?: any; groups?: DashGroup[] },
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
    const links = context?.template
      ? templateGroupLinks(context.template, context.groups, r.to, w.innerTab)
      : { paramGroups: {} as Record<string, string> };
    const paramGroups = { ...links.paramGroups, ...(w.paramGroups ?? {}) };
    const groupId = w.groupId || links.groupId;
    const next: any = {
      ...fresh,
      id: w.id,
      innerTab: w.innerTab,
      ...(Object.keys(paramGroups).length && { paramGroups }),
      ...(groupId && { groupId }),
    };
    if (r.sameId) {
      if (w.name !== undefined) next.name = w.name;
      if (w.title !== undefined) next.title = w.title;
      if (w.storage) next.storage = w.storage;
      if (Array.isArray(fresh.params)) next.params = keptParams(fresh.params, w.params);
    }
    out.push(next);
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

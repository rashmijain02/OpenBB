// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// App switcher for the three advisor apps (#1487). Workspace has no native
// link between apps: the Apps page creates a dashboard from an app template,
// or reuses one. This switcher opens the newest dashboard made from the
// target app whose tabs match the app's CURRENT template; only when none
// exists does it create one from that template (the Apps page's own
// createCustomTemplateTab path, which the overlay patch also makes reuse a
// current-layout dashboard: Gitea openbb-feedback#2), so repeated clicks
// never add copies and an older saved layout is never reused.
// A dashboard whose tabs match but which still holds retired or moved
// widgets (#1533, widget fingerprint in appReuse.ts) offers "Migrate": on
// the owner's confirmation it rebinds those widgets to their current
// definitions (createSourceWidget), joins them to the template's parameter
// groups and drops the ones no backend serves. Widgets of other connections
// or instances, the user's edits, positions and tabs are kept. This is the
// only migration path (seed_workspace.py --report-dashboards only reports);
// nothing else modifies or deletes a dashboard.
import { useMemo, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { useAppStore } from "~/lib/state/app";
import { useBackendConnectorStore } from "~/lib/state/backendConnector";
import { createSourceWidget } from "~/components/DataConnectors/common/helpers";
import { createCustomTemplateTab } from "~/lib/utils/createTemplates";
import {
  type DashItem,
  type LayoutManifest,
  applyMigration,
  dashboardTabs,
  isFromApp,
  layoutStatus,
  newestAppDashboard,
  planMigration,
  switchTarget,
  templateTabs,
  widgetOrigin,
  widgetPrefix,
} from "./appReuse";
import layoutManifest from "./layoutManifest.json";

const MANIFEST = layoutManifest as LayoutManifest;

export { dashboardTabs, isFromApp, newestAppDashboard, templateTabs };

export const ADVISOR_APPS = [
  "Personal Financial Advisor",
  "Trading Intelligence",
  "Portfolio Manager",
] as const;

/** The connected backend source and template that publish the named app. */
function findTemplate(sources: any[], name: string): { source: any; template: any } | undefined {
  for (const source of sources ?? []) {
    const template = (source?.templates ?? []).find((t: any) => t?.name === name);
    if (template) return { source, template };
  }
  return undefined;
}

export default function AppSwitcher({ dashboardId }: { dashboardId: string }) {
  const items = useAppStore((s) => s.items) as Record<string, DashItem> | undefined;
  const addTab = useAppStore((s) => (s as any).addTab);
  const updateWidget = useAppStore((s) => (s as any).updateWidget);
  const removeWidget = useAppStore((s) => (s as any).removeWidget);
  const sources = useBackendConnectorStore((s) => s.apiSources) as any[];
  const navigate = useNavigate();
  const current = useMemo(
    () => ADVISOR_APPS.find((name) => isFromApp(items?.[dashboardId], name)),
    [items, dashboardId],
  );
  const currentFound = current ? findTemplate(sources, current) : undefined;
  // This deployment's backends: a saved widget from another origin belongs
  // to another instance and is left alone.
  const manifest = useMemo<LayoutManifest>(() => {
    const own = new Set([MANIFEST.ownPrefix, ...Object.values(MANIFEST.widgets)]);
    const origins = (sources ?? [])
      .filter((s: any) => own.has(widgetPrefix({ endpoint: { url: s?.url } })))
      .map((s: any) => widgetOrigin({ endpoint: { url: s?.url } }))
      .filter(Boolean);
    return origins.length ? { ...MANIFEST, origins } : MANIFEST;
  }, [sources]);
  const status = currentFound
    ? layoutStatus(items?.[dashboardId], currentFound.template, manifest)
    : "current";
  const outdated = status === "tabs";
  const plan = useMemo(
    () => (status === "widgets" ? planMigration(items?.[dashboardId], manifest) : undefined),
    [status, items, dashboardId, manifest],
  );

  /** The current definition of a widget from the connected backend with that prefix. */
  const build = (widgetId: string, prefix: string) => {
    const source = (sources ?? []).find(
      (s: any) => widgetPrefix({ endpoint: { url: s?.url } }) === prefix && s?.widgets?.[widgetId],
    );
    return source ? createSourceWidget({ ...source.widgets[widgetId], widgetId }, source) : undefined;
  };

  const migrate = () => {
    const item = items?.[dashboardId];
    if (!plan || !item?.data?.widgets) return;
    const ok = window.confirm(
      `Migrate this dashboard to the current layout? ${plan.rebind.length} widget(s) are ` +
        `rebound to their current version and ${plan.drop.length} retired widget(s) are ` +
        "removed. Your other widgets, positions and tabs are kept.",
    );
    if (!ok) return;
    const before = new Map(item.data.widgets.map((w: any) => [w.id, w]));
    const context = { template: currentFound?.template, groups: item.data.groups };
    for (const w of applyMigration(item.data.widgets, plan, build, context)) {
      if (before.get(w.id) !== w) updateWidget(dashboardId, w);
    }
    for (const id of plan.drop) removeWidget(dashboardId, id);
  };

  // A create runs async (it saves, then navigates): a second click meanwhile
  // must not start another one.
  const creating = useRef(new Set<string>());

  const open = (name: string) => {
    const found = findTemplate(sources, name);
    const target = switchTarget(
      items,
      name,
      found?.template,
      creating.current.has(name),
      manifest,
    );
    if (target.kind === "open") {
      navigate(`/app/${target.index}`);
      return;
    }
    if (target.kind === "apps") {
      navigate("/app");
      return;
    }
    if (target.kind !== "create" || !found) return;
    creating.current.add(name);
    void createCustomTemplateTab({
      addTab,
      navigate,
      items: items as any,
      template: found.template,
      source: found.source,
      currentDashboard: dashboardId,
      dashboardBehavior: "new",
    }).finally(() => creating.current.delete(name));
  };

  return (
    <div
      className="flex flex-wrap items-center gap-1 text-xs"
      role="group"
      aria-label="Advisor apps"
      data-advisor-overlay="app-switcher"
    >
      <span className="text-light-600 dark:text-light-400">App</span>
      {ADVISOR_APPS.map((name) => (
        <button
          key={name}
          type="button"
          aria-current={current === name ? "page" : undefined}
          data-advisor-app={name}
          className={`h-7 rounded border px-2 ${
            current === name
              ? "border-brand-main bg-brand-main text-white"
              : "border-light-300 dark:border-dark-500"
          }`}
          onClick={() => (current !== name || outdated) && open(name)}
        >
          {name}
        </button>
      ))}
      {outdated && current && (
        <button
          type="button"
          data-advisor-overlay="outdated-layout"
          className="h-7 rounded border border-amber-500 bg-amber-500/20 px-2 font-semibold text-amber-600"
          title="This saved dashboard was made from an older layout of this app. It is kept as is."
          onClick={() => open(current)}
        >
          Older layout: open current
        </button>
      )}
      {plan && (
        <button
          type="button"
          data-advisor-overlay="migrate-layout"
          className="h-7 rounded border border-amber-500 bg-amber-500/20 px-2 font-semibold text-amber-600"
          title="This dashboard still holds widgets an older layout of this app used. Migrate rebinds them to the current widgets and keeps your own."
          onClick={migrate}
        >
          Outdated widgets: migrate
        </button>
      )}
    </div>
  );
}

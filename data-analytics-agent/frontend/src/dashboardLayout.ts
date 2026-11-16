import { z } from "zod";
import type { Dashboard, DashboardComponent } from "./types";

const maxWidgets = 60;
const identifier = z.string().min(1).max(100).regex(/^[a-zA-Z0-9][a-zA-Z0-9_-]*$/);
const wireWidgetId = z.string().max(100).regex(/^widget_[0-9]+$/);
const rootNode = z.strictObject({
  id: z.literal("root"),
  component: z.literal("DashboardGrid"),
  children: z.array(wireWidgetId).min(1).max(maxWidgets),
});
const widgetNode = z.strictObject({
  id: wireWidgetId,
  component: z.enum(["MetricRef", "ChartRef", "TableRef", "NoteRef"]),
  componentId: identifier,
  span: z.union([z.literal(1), z.literal(2), z.literal(3)]),
});
const surfaceResponse = z.strictObject({
  dashboard_id: identifier,
  revision_id: identifier,
  messages: z.tuple([
    z.strictObject({
      version: z.literal("1.0"),
      createSurface: z.strictObject({
        surfaceId: z.string().min(1).max(120),
        catalogId: z.literal("analytics-workspace:dashboard-layout-v1"),
        components: z.array(z.union([rootNode, widgetNode])).min(2).max(maxWidgets + 1),
        sendDataModel: z.literal(false),
      }),
    }),
  ]),
});

type WidgetNode = z.infer<typeof widgetNode>;
const widgetTypes = {
  metric: "MetricRef",
  chart: "ChartRef",
  table: "TableRef",
  text: "NoteRef",
} satisfies Record<DashboardComponent["type"], WidgetNode["component"]>;

export type LayoutWidget = { component: DashboardComponent; span: WidgetNode["span"] };

export function resolveDashboardLayout(
  payload: unknown,
  threadId: string,
  dashboard: Dashboard,
): LayoutWidget[] | null {
  const parsed = surfaceResponse.safeParse(payload);
  if (!parsed.success) return null;

  const { revision } = dashboard;
  const { dashboard_id, revision_id, messages } = parsed.data;
  const { surfaceId, components } = messages[0].createSurface;
  if (
    revision.thread_id !== threadId ||
    revision.dashboard_id !== dashboard_id ||
    revision.revision_id !== revision_id ||
    surfaceId !== `dashboard-${revision_id}`
  ) return null;

  const roots = components.filter((node) => node.component === "DashboardGrid");
  if (roots.length !== 1) return null;
  const [{ children }] = roots;
  if (children.length !== dashboard.components.length || components.length !== children.length + 1) {
    return null;
  }

  const resolvedById = new Map(dashboard.components.map((component) => [component.id, component]));
  const nodesById = new Map(components.map((node) => [node.id, node]));
  if (nodesById.size !== components.length || resolvedById.size !== children.length) return null;

  const layout: LayoutWidget[] = [];
  for (const id of children) {
    const node = nodesById.get(id);
    if (!node || node.component === "DashboardGrid") return null;
    const component = resolvedById.get(node.componentId);
    if (!component || widgetTypes[component.type] !== node.component) return null;
    layout.push({ component, span: node.span });
    resolvedById.delete(node.componentId);
  }
  return layout;
}

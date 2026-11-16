import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ArrowLeft } from "lucide-react";
import { api, APIError, message } from "./api";
import { DashboardWidget } from "./DashboardWidget";
import { Loading, valueText } from "./components";
import { resolveDashboardLayout } from "./dashboardLayout";
import type { LayoutWidget } from "./dashboardLayout";
import type { Dashboard } from "./types";

export function DashboardLayoutPreview({
  threadId,
  dashboard,
  onClose,
  onFailure,
}: {
  threadId: string;
  dashboard: Dashboard;
  onClose: () => void;
  onFailure: (description: string, stale?: boolean) => void;
}) {
  const [instruction, setInstruction] = useState("");
  const [layout, setLayout] = useState<LayoutWidget[] | null>(null);
  const [working, setWorking] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const revision = dashboard.revision;
  const appliedFilters = dashboard.filters.flatMap((filter) => {
    const selected = revision.applied_filters[filter.id] ?? [];
    return selected.length ? [`${filter.label}: ${selected.map(valueText).join(" – ")}`] : [];
  });

  useEffect(() => {
    heading.current?.focus();
    return () => controller.current?.abort();
  }, []);

  async function generate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const requestedLayout = instruction.trim();
    if (!requestedLayout || controller.current) return;

    const request = new AbortController();
    controller.current = request;
    setWorking(true);
    setLayout(null);

    try {
      const thread = encodeURIComponent(threadId);
      const dashboardId = encodeURIComponent(revision.dashboard_id);
      const payload = await api<unknown>(`/api/conversations/${thread}/dashboards/${dashboardId}/surface`, {
        method: "POST",
        body: JSON.stringify({ expected_revision: revision.revision_id, instruction: requestedLayout }),
        signal: request.signal,
      });
      if (request.signal.aborted) return;
      const resolved = resolveDashboardLayout(payload, threadId, dashboard);
      if (resolved) setLayout(resolved);
      else onFailure("The generated layout could not be verified for this dashboard revision.");
    } catch (error) {
      if (!request.signal.aborted) {
        onFailure(message(error), error instanceof APIError && error.status === 409);
      }
    } finally {
      if (controller.current === request) controller.current = null;
      if (!request.signal.aborted) setWorking(false);
    }
  }

  return (
    <div className="dashboard-panel">
      <div className="canvas-heading">
        <div>
          <h2 ref={heading} tabIndex={-1}>Preview dashboard layout</h2>
          <p className="muted">{revision.spec.title} · Version {revision.version}</p>
          {revision.spec.description && (
            <details className="dashboard-scope">
              <summary>Scope and method</summary>
              <p>{revision.spec.description}</p>
            </details>
          )}
        </div>
        <button type="button" onClick={() => {
          controller.current?.abort();
          onClose();
        }}>
          <ArrowLeft size={15} aria-hidden="true" /> Back to dashboard
        </button>
      </div>
      <form className="view-editor" aria-busy={working} onSubmit={(event) => void generate(event)}>
        <label>
          Layout instructions
          <textarea
            value={instruction}
            onChange={(event) => setInstruction(event.target.value)}
            placeholder="Put the sales chart first and make the table full width."
            maxLength={500}
            readOnly={working}
            required
          />
        </label>
        <button
          className="primary"
          type="submit"
          disabled={!instruction.trim()}
          aria-disabled={working || undefined}
        >
          Generate preview
        </button>
      </form>
      {working && <Loading label="Generating dashboard layout…" />}
      {layout && (
        <section aria-label="Dashboard layout preview">
          <p className="small muted" role="status">Layout preview ready.</p>
          {appliedFilters.length > 0 && (
            <p className="small applied-state">Applied filters · {appliedFilters.join(" · ")}</p>
          )}
          <div className="dashboard-grid">
            {layout.map(({ component, span }) => (
              <DashboardWidget key={component.id} component={component} span={span} threadId={threadId} readOnly />
            ))}
          </div>
          <div className="freshness">
            <span>Source completeness: unknown</span>
            {dashboard.freshness.some((item) => item.snapshot_kind === "upload") && (
              <span>Files are saved snapshots.</span>
            )}
          </div>
        </section>
      )}
    </div>
  );
}

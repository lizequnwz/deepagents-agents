import type { ComponentProps, ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import { ChartFigure, DataTable, Empty, valueText } from "./components";
import type { DashboardComponent } from "./types";

type ChartControls = Pick<
  ComponentProps<typeof ChartFigure>,
  "resultId" | "selectionFields" | "onInvestigate" | "interactionDisabled"
>;

export function DashboardWidget({
  component,
  threadId,
  span = component.span,
  headingAction,
  metricEditor,
  chartControls,
  readOnly = false,
}: {
  component: DashboardComponent;
  threadId: string;
  span?: number;
  headingAction?: ReactNode;
  metricEditor?: ReactNode;
  chartControls?: ChartControls;
  readOnly?: boolean;
}) {
  const chartId = readOnly ? undefined : component.chart_id ?? undefined;
  return (
    <section className={`dashboard-widget widget-${component.type} span-${span}`}>
      <div className="widget-heading">
        <h3>{component.title}</h3>
        {headingAction}
      </div>
      {component.type === "metric" ? (
        <>
          <div className="metric-value">
            {component.formatted_value ?? valueText(component.value)}
          </div>
          {metricEditor}
          {component.body && <p className="muted small">{component.body}</p>}
        </>
      ) : component.type === "chart" ? (
        chartId || component.figure ? (
          <ChartFigure
            key={component.chart_id ?? component.result_id ?? component.id}
            threadId={threadId}
            chartId={chartId}
            figure={component.figure ?? undefined}
            title={component.title}
            {...chartControls}
          />
        ) : (
          <Empty title="No data for this selection">
            {readOnly
              ? "No rows match the dashboard’s applied filters."
              : "Adjust the filters to see a chart. The previous chart is preserved in its earlier revision."}
          </Empty>
        )
      ) : component.type === "table" ? (
        <>
          <DataTable columns={component.columns ?? undefined} rows={component.rows ?? []} />
          <p className="small muted">
            Preview: at most 10 rows
            {component.row_count != null ? ` of ${component.row_count.toLocaleString()}` : ""}.
          </p>
        </>
      ) : (
        <div className="markdown">
          <ReactMarkdown>{component.body ?? ""}</ReactMarkdown>
        </div>
      )}
      {component.warnings?.map((warning, i) => (
        <p className="small warning-text" key={i}>{warning}</p>
      ))}
      {component.notes?.map((note, i) => (
        <p className="small muted" key={`note-${i}`}>{note}</p>
      ))}
    </section>
  );
}

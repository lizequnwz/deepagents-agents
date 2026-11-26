"""Coordinator-owned dashboard composition and direct layout updates."""

import json
from typing import Literal

from langchain.tools import ToolRuntime, tool

from data_analytics_agent.agents.text_to_sql.tools import _runtime_context
from data_analytics_agent.dashboard.schemas import (
    DashboardSpec,
    DashboardViewEdit,
    MetricComponent,
)
from data_analytics_agent.dashboard.service import DashboardService
from data_analytics_agent.reporting.formats import validate_number_format
from data_analytics_agent.reporting.tools import (
    build_default_report_spec,
    generate_report,
)
from data_analytics_agent.schemas import FinalAnswer


def create_dashboard_tool(results, analyses, runs, reports, dashboards, *, source_id):
    service = DashboardService(results, analyses, runs, reports, dashboards)

    @tool
    def create_dashboard(
        dashboard_json: str,
        runtime: ToolRuntime,
        auto_report: bool = False,
    ) -> dict:
        """Prepare a persistent dashboard from DashboardSpec JSON after publish_findings.

        JSON shape: {"title": str, "description": str, "components": [
          {"id": str, "type": "metric", "span": 1, "metric": {"label": str, "result_id": str, "column": str, "row_index": 0, "number_format": ",.2f", "prefix": "", "suffix": ""}},
          {"id": str, "type": "chart", "span": 3, "chart_id": str},
          {"id": str, "type": "table", "span": 3, "title": str, "result_id": str, "columns": [str], "row_limit": 25},
          {"id": str, "type": "text", "span": 3, "title": str, "body": str}
        ], "filters": [
          {"id": str, "label": str, "kind": "category"|"date_range", "bindings": [{"component_id": str, "column": str}]}
        ]}.
        For dashboard actions, preserve component IDs/types and filter definitions.
        Set auto_report=True to deterministically generate and attach the matching
        HTML report in the same call without calling create_report separately.
        """
        context = _runtime_context(runtime)
        if saved := runs.storage.committed(context.run_id, runtime.tool_call_id):
            return json.loads(saved)
        try:
            run = runs.get(context.run_id)
            if run.findings is None:
                raise ValueError("Call publish_findings before creating the dashboard.")
            spec = DashboardSpec.model_validate_json(dashboard_json)
            for component in spec.components:
                if isinstance(component, MetricComponent):
                    validate_number_format(component.metric.number_format)
            service.validate_spec(
                spec,
                thread_id=context.thread_id,
                source_id=source_id,
                findings=run.findings,
            )
            action = dashboards.action_for_run(context.run_id)
            options = {}
            if action:
                previous, applied = service.validate_action_spec(
                    spec, action, thread_id=context.thread_id, source_id=source_id
                )
                options = dict(
                    dashboard_id=previous.dashboard_id,
                    expected_revision=previous.revision_id,
                    applied_filters=applied,
                    saved_filter_values=applied,
                )
                question = previous.question
            else:
                question = context.question
            revision = dashboards.create_candidate(
                spec,
                thread_id=context.thread_id,
                source_id=source_id,
                run_id=context.run_id,
                question=question,
                request_id=runtime.tool_call_id,
                **options,
            )
            report_payload = None
            if auto_report:
                report_spec = build_default_report_spec(
                    run.findings,
                    title=spec.title,
                    question=question,
                    dashboard_spec=spec,
                    result_store=results,
                    thread_id=context.thread_id,
                    source_id=source_id,
                    previous_report_id=run.previous_report_id,
                )
                runs.save_report_spec(
                    context.run_id, report_spec.model_dump(mode="json")
                )
                runs.set_phase(context.run_id, "preparing_report")
                artifact = generate_report(
                    report_spec,
                    thread_id=context.thread_id,
                    source_id=source_id,
                    result_store=results,
                    analysis_store=analyses,
                    run_store=runs,
                    report_store=reports,
                    findings=run.findings,
                )
                runs.attach_report(context.run_id, artifact.reference())
                report_payload = artifact.reference().model_dump(mode="json")
            response = {
                "ok": True,
                "dashboard_id": revision.dashboard_id,
                "revision_id": revision.revision_id,
                "version": revision.version,
                "message": (
                    "Dashboard and matching report are ready. Turn complete."
                    if report_payload
                    else "Dashboard prepared. Create its HTML report to publish the revision."
                ),
            }
            if report_payload:
                response["report"] = report_payload
            runs.storage.commit(
                context.run_id, runtime.tool_call_id, json.dumps(response)
            )
            return response
        except (ValueError, KeyError, IndexError, TypeError, OSError) as exc:
            return {"ok": False, "error": str(exc), "retryable": True}

    return create_dashboard


def create_update_dashboard_view_tool(
    results, analyses, runs, reports, dashboards, *, source_id
):
    service = DashboardService(results, analyses, runs, reports, dashboards)

    @tool
    def update_dashboard_view(
        runtime: ToolRuntime,
        dashboard_id: str | None = None,
        title: str | None = None,
        component_order: list[str] | None = None,
        component_spans: dict[str, Literal[1, 2, 3]] | None = None,
    ) -> dict:
        """Update layout order, panel widths (span 1/2/3), or title of an existing saved dashboard directly.

        Use this for layout-only or title-only dashboard requests instead of
        re-running SQL, publish_findings, create_dashboard, or create_report.
        If dashboard_id is omitted, updates the latest saved dashboard in this conversation.
        """
        context = _runtime_context(runtime)
        if saved := runs.storage.committed(context.run_id, runtime.tool_call_id):
            return json.loads(saved)
        try:
            target_id = dashboard_id
            if not target_id:
                existing = dashboards.list_for_conversation(
                    context.thread_id, source_id=source_id
                )
                if not existing:
                    return {
                        "ok": False,
                        "error": "No saved dashboard exists in this conversation to update.",
                    }
                target_id = existing[0].dashboard_id
            current = dashboards.get(target_id, context.thread_id, source_id=source_id)
            edit = DashboardViewEdit(
                expected_revision=current.revision_id,
                request_id=f"{context.run_id}:{runtime.tool_call_id}",
                title=title,
                component_order=component_order,
                component_spans=component_spans,
            )
            updated = service.edit_view(
                target_id, context.thread_id, source_id=source_id, edit=edit
            )
            report_ref = None
            if updated.report_id:
                report_ref = reports.get(
                    updated.report_id, context.thread_id, source_id=source_id
                ).reference()
                runs.attach_report(context.run_id, report_ref)
            summary = f"Updated dashboard **{updated.spec.title}** (version {updated.version}) layout without recomputing evidence."
            runs.publish(
                context.run_id,
                FinalAnswer(answer=summary, report=report_ref),
            )
            response = {
                "ok": True,
                "dashboard_id": updated.dashboard_id,
                "revision_id": updated.revision_id,
                "version": updated.version,
                "component_order": [c.id for c in updated.spec.components],
                "component_spans": {c.id: c.span for c in updated.spec.components},
                "message": "Dashboard layout updated. Turn complete.",
            }
            runs.storage.commit(
                context.run_id, runtime.tool_call_id, json.dumps(response)
            )
            return response
        except (ValueError, KeyError, OSError) as exc:
            return {"ok": False, "error": str(exc), "retryable": True}

    return update_dashboard_view

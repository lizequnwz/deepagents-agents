"""Direct artifact references and published analytical findings."""

from langchain.tools import tool, ToolRuntime
from langchain_core.tools import ToolException
from data_analytics_agent.steering import PendingCorrections
from data_analytics_agent.agents.text_to_sql.tools import _runtime_context
from data_analytics_agent.schemas import FinalAnswer, ResultReference
from data_analytics_agent.evidence import EvidenceResolver
from data_analytics_agent.datasets import StoreNotFound


def resolve_answer(response, *, thread_id, source_id, results, analyses, runs):
    evidence = EvidenceResolver(
        thread_id=thread_id,
        source_id=source_id,
        results=results,
        analyses=analyses,
        runs=runs,
    )
    for key in response.result_ids:
        evidence.result(key)
    analytical = [evidence.analysis(key) for key in response.analysis_ids]
    charts = [evidence.chart(key) for key in response.chart_ids]
    if not response.partial and any(
        analysis.outcome != "analysis_completed" for analysis in analytical
    ):
        raise ValueError(
            "Selected unfinished analyses require partial findings and their unresolved questions."
        )
    superseded = {
        key
        for analysis in analytical
        for execution in analysis.executions
        for key in execution.output_datasets.values()
        if key not in analysis.final_result_ids
    }
    material = list(
        dict.fromkeys(
            [
                *response.result_ids,
                *(key for analysis in analytical for key in analysis.final_result_ids),
                *(chart.result_id for chart in charts),
            ]
        )
    )
    if superseded.intersection(
        [
            *response.result_ids,
            *(chart.source_result_id or chart.result_id for chart in charts),
        ]
    ):
        raise ValueError(
            "A selected dataset/chart uses superseded analytical output; select the analysis's final_result_ids or run a new analysis."
        )
    selected = evidence.results
    primary = next(iter(material), None)
    ordered = material
    from data_analytics_agent.documents import get_document

    document_ids = list(response.document_ids)
    for result in selected.values():
        if result.upload_provenance and result.upload_provenance.document_reference:
            document_ids.append(
                result.upload_provenance.document_reference["document_id"]
            )
    documents = [
        get_document(runs.storage, key, thread_id, source_id)
        for key in dict.fromkeys(document_ids)
    ]
    return FinalAnswer(
        answer=response.answer,
        primary_result_id=primary,
        results=[
            ResultReference(
                result_id=key,
                executed_sql=selected[key].executed_sql,
                originating_question=selected[key].originating_question,
                short_label=selected[key].short_label,
            )
            for key in ordered
        ],
        analyses=analytical,
        charts=charts,
        assumptions=response.assumptions,
        partial=response.partial,
        unresolved_questions=response.unresolved_questions,
        documents=[
            {
                "document_id": doc.document_id,
                "filename": doc.filename,
                "sha256": doc.sha256,
                "page_count": doc.page_count,
            }
            for doc in documents
        ],
    )


def create_presentation_tools(
    results, analyses, runs, conversations, *, source_id, reports=None
):
    from data_analytics_agent.schemas import CoordinatorResponse

    @tool
    def publish_findings(
        findings: CoordinatorResponse,
        runtime: ToolRuntime,
        auto_report: bool = False,
        report_title: str | None = None,
    ) -> dict:
        """Publish final supported findings over saved evidence.

        Include ordered chart_ids and analysis_ids, all material dataset IDs,
        and explicit partial/unresolved_questions if analysis is incomplete.
        For standard answers (scalars, rankings, charts, non-dashboard turns),
        set auto_report=True (with an optional report_title) to publish and
        deterministically generate the HTML export in one step without calling
        create_report. Leave auto_report=False when building a dashboard next or
        when the user explicitly requested a custom editorial report layout.
        """
        context = _runtime_context(runtime)
        try:
            answer = resolve_answer(
                findings,
                thread_id=context.thread_id,
                source_id=source_id,
                results=results,
                analyses=analyses,
                runs=runs,
            )
        except (StoreNotFound, ValueError) as exc:
            raise ToolException(
                "Findings were not published: a referenced artifact is unknown, "
                f"invalid, or outside this conversation ({exc}). Use list_conversation_results "
                "or list_conversation_analyses or list_conversation_charts. "
                "Correct the references and retry; reuse saved evidence "
                "without repeating successful analysis."
            ) from exc
        if (
            runs.diagnostics(context.run_id).active_ms
            >= getattr(runs, "analysis_budget_seconds", 900) * 1000
        ):
            answer = answer.model_copy(
                update={
                    "partial": True,
                    "unresolved_questions": answer.unresolved_questions
                    or [
                        "The analysis budget ended before the investigation was finished."
                    ],
                }
            )
        try:
            runs.publish(context.run_id, answer)
        except (PendingCorrections, ValueError) as exc:
            raise ToolException(str(exc)) from exc
        has_evidence = bool(answer.results or answer.analyses or answer.charts)
        dashboard_requested = bool(
            runs.storage.get("dashboard_requests", context.run_id, dict)
        )
        if auto_report and reports is not None and has_evidence and not dashboard_requested:
            from data_analytics_agent.reporting.tools import (
                build_default_report_spec,
                generate_report,
            )

            try:
                spec = build_default_report_spec(
                    answer,
                    title=report_title,
                    question=context.question,
                    result_store=results,
                    thread_id=context.thread_id,
                    source_id=source_id,
                    previous_report_id=runs.get(context.run_id).previous_report_id,
                )
                runs.save_report_spec(context.run_id, spec.model_dump(mode="json"))
                runs.set_phase(context.run_id, "preparing_report")
                artifact = generate_report(
                    spec,
                    thread_id=context.thread_id,
                    source_id=source_id,
                    result_store=results,
                    analysis_store=analyses,
                    run_store=runs,
                    report_store=reports,
                    findings=answer,
                )
            except (ValueError, KeyError, IndexError, TypeError, OSError) as exc:
                raise ToolException(
                    f"Findings are saved, but automatic report generation failed ({exc}). "
                    "Revise chart/evidence selections or call create_report to complete."
                ) from exc
            runs.attach_report(context.run_id, artifact.reference())
            return {
                "ok": True,
                "report": artifact.reference().model_dump(mode="json"),
                "message": "Findings and deterministic report are ready. Turn complete.",
            }
        return {
            "ok": True,
            "message": "Findings are visible. Create their dashboard or HTML report now.",
        }

    @tool
    def save_investigation(
        objective: str,
        completed_steps: list[str],
        findings: list[str],
        unresolved_questions: list[str],
        runtime: ToolRuntime,
        assumptions: list[str] | None = None,
    ) -> dict:
        """Save a compact investigation record for continuation and future turns."""
        context = _runtime_context(runtime)
        conversations.save_investigation(
            context.thread_id,
            dict(
                objective=objective,
                completed_steps=completed_steps,
                findings=findings,
                unresolved_questions=unresolved_questions,
                assumptions=assumptions or [],
            ),
        )
        return {"ok": True}

    publish_findings.handle_tool_error = True
    return [publish_findings, save_investigation]


def create_list_conversation_charts_tool(runs, *, source_id):
    @tool
    def list_conversation_charts(
        runtime: ToolRuntime, offset: int = 0, limit: int = 20
    ) -> dict:
        """Discover exact saved chart references and versions for this conversation."""
        context = _runtime_context(runtime)
        charts = [
            {
                key: entry["spec"].get(key)
                for key in (
                    "chart_id",
                    "title",
                    "chart_type",
                    "result_id",
                    "source_result_id",
                    "version",
                    "previous_chart_id",
                )
            }
            for entry in runs.storage.load_matching(
                "charts", dict, thread_id=context.thread_id, source_id=source_id
            ).values()
        ]
        offset, limit = max(0, offset), max(1, min(limit, 50))
        return {"total": len(charts), "charts": charts[offset : offset + limit]}

    return list_conversation_charts

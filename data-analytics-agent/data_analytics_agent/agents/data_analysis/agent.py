"""Generic iterative analysis specialist, distinct from descriptive SQL."""

from pathlib import Path

from langchain.agents.middleware import HumanInTheLoopMiddleware
from data_analytics_agent.handoff import AssignmentMiddleware
from data_analytics_agent.agents.data_analysis.tools import create_analysis_tools
from data_analytics_agent.agents.text_to_sql.tools import (
    create_inspect_conversation_result_tool,
    create_list_conversation_results_tool,
)


def _load_core_analysis_skill(project_root: Path | None) -> str:
    """Preload the core data-analysis SKILL.md body to avoid a mandatory read_file turn."""

    if project_root is None:
        return ""
    skill_path = project_root / "skills" / "analysis" / "data-analysis" / "SKILL.md"
    if not skill_path.is_file():
        return ""
    raw = skill_path.read_text(encoding="utf-8")
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            raw = parts[2]
    return raw.strip()


def build_data_analysis_subagent(
    *,
    source,
    result_store,
    run_store,
    analysis_store,
    execution_limits,
    model,
    permissions,
    require_approval,
    middleware=None,
    project_root: Path | None = None,
):
    tools = create_analysis_tools(
        result_store,
        run_store,
        analysis_store,
        source_id=source.source_id,
        limits=execution_limits,
    )
    tools += [
        create_inspect_conversation_result_tool(
            result_store,
            source_id=source.source_id,
            model_sample_rows=10,
            run_store=None,
        ),
        create_list_conversation_results_tool(result_store, source_id=source.source_id),
    ]
    # Keep HumanInTheLoopMiddleware ahead of budget middleware in spec["middleware"]
    # (rather than spec["interrupt_on"]) so ToolCallLimitMiddleware.after_model runs
    # first in reverse order and never prompts approval for over-budget calls.
    review = (
        [
            HumanInTheLoopMiddleware(
                interrupt_on={
                    "execute_analysis_python": {
                        "allowed_decisions": ["approve", "edit", "reject"]
                    }
                }
            )
        ]
        if require_approval
        else []
    )
    core_skill = _load_core_analysis_skill(project_root)
    if core_skill:
        skill_section = (
            "\n\nCore data-analysis skill (preloaded; read reference docs on demand via `read_file`):\n"
            "- `/project/skills/analysis/data-analysis/references/practical-workflows.md`\n"
            "- `/project/skills/analysis/data-analysis/references/time-series.md`\n"
            "- `/project/skills/analysis/data-analysis/references/regression.md`\n"
            "- `/project/skills/analysis/data-analysis/references/statistical-graphics.md`\n\n"
            f"{core_skill}"
        )
    else:
        skill_section = ""
    spec = {
        "name": "data-analysis",
        "description": "Explore datasets, investigate trends and seasonality, test hypotheses, evaluate predictive models and forecasts with iterative Python. Source data retrieval remains with text-to-SQL.",
        "model": model,
        "tools": tools,
        "permissions": permissions,
        "middleware": [
            AssignmentMiddleware(
                run_store,
                "data-analysis",
                analyses=analysis_store,
                source_id=source.source_id,
            ),
            *review,
            *(middleware or []),
        ],
        "system_prompt": f"""You are the data-analysis specialist for {source.name}.
Inspect the assigned datasets, execute Python, examine the results, and revise as needed.
Each call starts a fresh process with named DataFrames in datasets. For inputs={{'sales': '<saved ID>'}}, access
the frame as datasets['sales']; no bare variable sales/source/data is created. Save intermediate data in output_datasets;
reuse those artifact IDs in later inputs. Return compact analysis_outputs.
Keep source units exactly as declared; when unspecified use source units, never dollars.
First/last observed dates do not establish completeness. Preserve all requested
periods unless an explicit source cutoff establishes partial coverage.
Use the simplest defensible methods. Distinguish associations from causes.
Keep scope aligned with this assignment. Do not repeat a sibling assignment's methods merely because the overall question mentions them. Do not replace the requested
outcome with a convenient proxy. Do not analyze incomplete prefixes.
You may execute several successful steps. Use failures to repair the code;
do not repeat unchanged failing code. Stop when evidence is sufficient or
execution reports that the analysis budget is exhausted.
If source data is missing, finish with needs_sql_reshape and a complete business
request specifying population, grain, dates, fields and intended analysis.
Do not query source databases yourself. The coordinator will retrieve data and
may assign you again with the saved findings and execution IDs.
Finish using finish_analysis; application code attaches this assignment’s executions and inputs. The
coordinator owns the user-facing answer, shared charts, and HTML report.
If finish_analysis returns ok=false, correct its exact references and retry.
A successful finish saves and returns the authoritative result to the coordinator automatically.{skill_section}
""",
    }
    if not core_skill:
        spec["skills"] = ["/project/skills/analysis/"]
    return spec

"""Verification tests for architectural, schema, SQL, agent, and Streamlit simplifications."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from data_analytics_agent.agents.text_to_sql.tools import create_query_saved_results_tool
from data_analytics_agent.api import Services, create_app
from data_analytics_agent.backends.validation import SQLValidationError
from data_analytics_agent.dashboard.schemas import TableComponent
from data_analytics_agent.dashboard.store import DashboardStore
from data_analytics_agent.dashboard.tools import (
    create_dashboard_tool,
    create_update_dashboard_view_tool,
)
from data_analytics_agent.handoff import ReportCompletionMiddleware, record_dataset
from data_analytics_agent.presentation import create_presentation_tools
from data_analytics_agent.reporting.schemas import ReportMetric
from data_analytics_agent.schemas import CoordinatorResponse
from data_analytics_agent.semantic import load_semantic_catalog
from data_analytics_agent.semantic_context import (
    CONTEXT_BUDGET,
    INLINE_CONTEXT_HEADER,
    render_sql_context,
)
from data_analytics_agent.semantic_sql import validate_semantic_sql
from data_analytics_agent.ui.api_client import APIError, AgentAPIClient
from data_analytics_agent.ui.dashboards import (
    extract_plotly_selection_values,
    pack_dashboard_rows,
)
from tests.test_dashboards import dashboard as dashboard  # noqa: PLC0414
from tests.test_presentation_edits import presented as presented  # noqa: PLC0414


def test_builtin_semantic_catalogs_fit_inline_without_discovery():
    root = Path(__file__).resolve().parents[1]
    for name in ("chinook", "financial"):
        catalog = load_semantic_catalog(
            root / "semantic" / f"{name}.osi.yaml", dialect="sqlite"
        ).catalog
        assert catalog is not None
        rendered = render_sql_context(catalog, source_id=name, dialect="sqlite")
        assert rendered.startswith(INLINE_CONTEXT_HEADER)
        assert len(rendered) <= CONTEXT_BUDGET + len(INLINE_CONTEXT_HEADER)


def test_semantic_sql_supports_join_using_and_infers_canonical_metrics():
    root = Path(__file__).resolve().parents[1]
    catalog = load_semantic_catalog(
        root / "semantic" / "chinook.osi.yaml", dialect="sqlite"
    ).catalog
    assert catalog is not None

    # JOIN ... USING (...) resolves against declared relationships and auto-infers metrics
    grounding = validate_semantic_sql(
        """
        SELECT c.Country, SUM(i.Total) AS rev
        FROM Invoice i
        JOIN Customer c USING (CustomerId)
        GROUP BY c.Country
        """,
        catalog,
    )
    assert "invoices_to_customers" in grounding["relationship_names"]
    assert "total_revenue" in grounding["metric_names"]
    assert grounding["metric_columns"]["rev"] == "total_revenue"

    # Ungrounded USING join still rejected
    with pytest.raises(SQLValidationError):
        validate_semantic_sql(
            "SELECT a.Name FROM Artist a JOIN Genre g USING (Name)",
            catalog,
        )


def test_query_saved_results_allows_duckdb_generate_series_and_blocks_external(workspace):
    w = workspace
    saved = w.results.save(
        columns=["month", "amount"],
        rows=[{"month": "1998-01", "amount": 100}, {"month": "1998-03", "amount": 250}],
        thread_id=w.thread,
        source_id="test",
    )
    tool = create_query_saved_results_tool(w.results, w.runs, source_id="test")
    result = tool.func(
        query="""
        WITH cal AS (
            SELECT strftime(m, '%Y-%m') AS month
            FROM generate_series(DATE '1998-01-01', DATE '1998-03-01', INTERVAL '1 month') AS g(m)
        )
        SELECT cal.month, COALESCE(d.amount, 0) AS amount
        FROM cal LEFT JOIN d ON cal.month = d.month
        ORDER BY cal.month
        """,
        bindings={"d": saved.result_id},
        purpose="Calendar grid with zero-filled months",
        runtime=w.runtime("cal-grid"),
    )
    assert result["row_count"] == 3
    assert [row["month"] for row in result["sample_rows"]] == [
        "1998-01",
        "1998-02",
        "1998-03",
    ]

    with pytest.raises(Exception, match="Query only the explicitly bound"):
        tool.func(
            query="SELECT * FROM read_csv('secret.csv')",
            bindings={"d": saved.result_id},
            purpose="Disallowed external function",
            runtime=w.runtime("bad-fn"),
        )


def test_relaxed_table_row_limit_and_metric_suffix_schemas():
    table = TableComponent(
        id="monthly_table",
        result_id="res-1",
        title="1998 Monthly Cash Flow",
        row_limit=12,
    )
    assert table.row_limit == 12
    assert TableComponent(id="wide", result_id="res-1", row_limit=500).row_limit == 500

    metric = ReportMetric(
        label="Total inflow",
        result_id="res-1",
        column="inflow",
        suffix=" database monetary units",
    )
    assert metric.suffix == " database monetary units"


def test_dataset_receipt_includes_compact_sample_rows(workspace):
    w = workspace
    w.runs.begin_assignment(w.run, "assign-1", "text-to-sql", "Total sales")
    runtime = SimpleNamespace(
        state={"run_id": w.run, "assignment_id": "assign-1"},
        tool_call_id="c1",
    )
    rows = [{"month": f"2026-0{i}", "sales": i * 10} for i in range(1, 9)]
    record_dataset(
        w.runs,
        runtime,
        {
            "result_id": "r1",
            "columns": ["month", "sales"],
            "row_count": 8,
            "truncated": False,
            "sample_rows": rows,
        },
        "Monthly sales",
    )
    receipt = w.runs.assignment(w.run, "assign-1").datasets["r1"]
    assert len(receipt.sample_rows) == 5
    assert receipt.sample_rows[0] == {"month": "2026-01", "sales": 10}


def test_publish_findings_auto_report_skips_create_report_round_trip(workspace):
    w = workspace
    saved = w.results.save(
        columns=["status", "loans"],
        rows=[{"status": "A", "loans": 203}, {"status": "C", "loans": 403}],
        thread_id=w.thread,
        source_id="test",
        executed_sql="SELECT status, COUNT(*) AS loans FROM loan GROUP BY status",
    )
    tools = create_presentation_tools(
        w.results,
        w.analyses,
        w.runs,
        w.conversations,
        source_id="test",
        reports=w.reports,
    )
    publish = next(t for t in tools if t.name == "publish_findings")
    output = publish.func(
        findings=CoordinatorResponse(
            answer="Status C has 403 loans and Status A has 203 loans.",
            result_ids=[saved.result_id],
            assumptions=["Source completeness is unknown."],
        ),
        runtime=w.runtime("pub-auto"),
        auto_report=True,
        report_title="Loan counts by repayment status",
    )
    assert output["ok"] is True
    assert output["report"]["title"] == "Loan counts by repayment status"
    assert w.runs.report_reference(w.run) is not None
    middleware = ReportCompletionMiddleware(w.runs, DashboardStore(w.storage))
    assert middleware.before_model({"run_id": w.run}, None) == {"jump_to": "end"}


def test_create_dashboard_auto_report_and_direct_update_dashboard_view(dashboard):
    w = dashboard
    run_id = w.runs.create(w.thread, "test", "Create sales dashboard")
    w.runs.publish(run_id, w.runs.get(w.run).findings)
    runtime = SimpleNamespace(
        state={
            "thread_id": w.thread,
            "run_id": run_id,
            "source_id": "test",
            "question": "Create sales dashboard",
        },
        tool_call_id="dash-auto",
    )
    create_tool = create_dashboard_tool(
        w.results, w.analyses, w.runs, w.reports, w.dashboards, source_id="test"
    )
    created = create_tool.func(
        dashboard_json=w.spec.model_dump_json(),
        runtime=runtime,
        auto_report=True,
    )
    assert created["ok"] is True
    assert created["report"]["title"] == w.spec.title
    assert w.runs.report_reference(run_id) is not None

    # Direct layout reorder via update_dashboard_view skips SQL & report re-authoring
    layout_run = w.runs.create(
        w.thread, "test", "Put the chart first, full width, and move table below"
    )
    layout_runtime = SimpleNamespace(
        state={
            "thread_id": w.thread,
            "run_id": layout_run,
            "source_id": "test",
            "question": "Put the chart first, full width, and move table below",
        },
        tool_call_id="layout-1",
    )
    update_tool = create_update_dashboard_view_tool(
        w.results, w.analyses, w.runs, w.reports, w.dashboards, source_id="test"
    )
    updated = update_tool.func(
        runtime=layout_runtime,
        dashboard_id=w.revision.dashboard_id,
        component_order=["trend", "sales", "detail"],
        component_spans={"trend": 3, "sales": 1, "detail": 3},
    )
    assert updated["ok"] is True
    assert updated["component_order"] == ["trend", "sales", "detail"]
    assert updated["component_spans"]["trend"] == 3
    assert w.runs.report_reference(layout_run)["report_id"] == w.revision.report_id
    middleware = ReportCompletionMiddleware(w.runs, w.dashboards)
    assert middleware.before_model({"run_id": layout_run}, None) == {"jump_to": "end"}


def test_a2ui_surface_endpoint_removed(presented, test_settings):
    w = presented
    services = Services(
        settings=test_settings,
        storage=w.storage,
        results=w.results,
        runs=w.runs,
        conversations=w.conversations,
        analyses=w.analyses,
        reports=w.reports,
    )
    with TestClient(create_app(services)) as client:
        created = client.post(
            f"/api/conversations/{w.thread}/dashboards",
            json={"run_id": w.run, "request_id": "check-a2ui-removed"},
        )
        assert created.status_code == 201
        dash_id = created.json()["revision"]["dashboard_id"]
        rev_id = created.json()["revision"]["revision_id"]
        response = client.post(
            f"/api/conversations/{w.thread}/dashboards/{dash_id}/surface",
            json={"expected_revision": rev_id, "instruction": "Reorder"},
        )
        assert response.status_code == 404


def test_storage_load_matching_filters_in_sqlite(workspace):
    w = workspace
    w.storage.put("charts", "c1", {"thread_id": "t1", "source_id": "s1", "v": 1}, dict)
    w.storage.put("charts", "c2", {"thread_id": "t2", "source_id": "s1", "v": 2}, dict)
    matched = w.storage.load_matching("charts", dict, thread_id="t1", source_id="s1")
    assert list(matched) == ["c1"]


def test_streamlit_dashboard_grid_packing_and_selection_helpers():
    components = [
        {"id": "m1", "type": "metric", "span": 1},
        {"id": "m2", "type": "metric", "span": 1},
        {"id": "m3", "type": "metric", "span": 1},
        {"id": "chart1", "type": "chart", "span": 2},
        {"id": "note1", "type": "text", "span": 1},
        {"id": "tbl1", "type": "table", "span": 3},
    ]
    rows = pack_dashboard_rows(components)
    assert [(kind, [c["id"] for c in items]) for kind, items in rows] == [
        ("metrics", ["m1", "m2", "m3"]),
        ("grid", ["chart1", "note1"]),
        ("grid", ["tbl1"]),
    ]

    picked = extract_plotly_selection_values(
        {"selection": {"points": [{"x": "North"}, {"x": "South"}, {"x": "North"}]}},
        "x",
    )
    assert picked == ["North", "South"]


def test_streamlit_opens_saved_dashboard_by_default_with_native_grid(
    dashboard, test_settings, monkeypatch
):
    w = dashboard
    services = Services(
        settings=test_settings,
        storage=w.storage,
        results=w.results,
        runs=w.runs,
        conversations=w.conversations,
        analyses=w.analyses,
        reports=w.reports,
    )
    with TestClient(create_app(services)) as api:

        def request(self, method, path, **kwargs):
            kwargs.pop("timeout", None)
            response = api.request(method, path, **kwargs)
            if response.status_code >= 400:
                raise APIError(
                    str(response.json().get("detail")), status_code=response.status_code
                )
            return response.json()

        monkeypatch.setattr(AgentAPIClient, "request", request)
        app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"))
        app.query_params["thread_id"] = w.thread
        app.run(timeout=15)
        assert not app.exception
        # Dashboard canvas opens by default without user clicking an expander!
        assert any(s.value == "Sales by region" for s in app.subheader)
        assert any(m.label == "Sales" for m in app.metric)
        assert any(t.label == "Edit layout" for t in app.toggle)
        assert any(t.label == "Create interactive dashboard" for t in app.toggle)

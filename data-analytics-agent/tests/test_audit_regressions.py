"""Regression tests covering architecture, persistence, semantic, worker, dashboard, and UI bug fixes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from openpyxl import Workbook
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from data_analytics_agent.agents.data_analysis.runner import (
    PythonExecutionLimits,
    execute_python,
)
from data_analytics_agent.agents.text_to_sql.tools import create_query_saved_results_tool
from data_analytics_agent.analysis.exploration import explore_dataset
from data_analytics_agent.analysis.prediction import evaluate_prediction
from data_analytics_agent.api import Services
from data_analytics_agent.dashboard.schemas import (
    DashboardAction,
    DashboardActionRecord,
    DashboardSpec,
    TextComponent,
)
from data_analytics_agent.dashboard.store import DashboardStore
from data_analytics_agent.dashboard.tools import create_update_dashboard_view_tool
from data_analytics_agent.excel import ExcelSelection, read_excel_table
from data_analytics_agent.execution import cancellable_query
from data_analytics_agent.export_replay import check_diagnostics
from data_analytics_agent.forecasting import ForecastEvaluationRequest, evaluate_forecast
from data_analytics_agent.handoff import AssignmentMiddleware
from data_analytics_agent.persistence import LocalStorage
from data_analytics_agent.reporting.renderer import render_report
from data_analytics_agent.reporting.schemas import ReportSpec
from data_analytics_agent.semantic import load_semantic_catalog
from data_analytics_agent.semantic_context import build_semantic_context
from data_analytics_agent.semantic_sql import validate_semantic_sql
from data_analytics_agent.ui.dashboards import _parse_iso_date
from data_analytics_agent.uploads import UploadReview, confirm_upload, stage_upload
from data_analytics_agent.visualization.geocoding import USLocationResolver


def test_reentrant_savepoint_prevents_self_deadlock_and_closes_cross_thread(tmp_path):
    storage = LocalStorage(tmp_path)
    with storage.connect() as outer:
        outer.execute("BEGIN IMMEDIATE")
        storage.put("items", "k1", {"v": 1}, dict)
        assert storage.get("items", "k1", dict) == {"v": 1}

    # Verify rollback of nested savepoint leaves outer transaction intact
    with storage.connect() as outer:
        outer.execute("BEGIN IMMEDIATE")
        storage.put("items", "k2", {"v": 2}, dict)
        with pytest.raises(RuntimeError):
            with storage.connect():
                storage.put("items", "k3", {"v": 3}, dict)
                raise RuntimeError("inner abort")
    assert storage.get("items", "k2", dict) == {"v": 2}
    assert storage.get("items", "k3", dict) is None

    # Open connection on worker thread and verify main-thread close() closes all handles cleanly
    with ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(lambda: storage.put("items", "worker", {"ok": True}, dict)).result()
    assert len(storage._connections) >= 2
    storage.close()
    assert storage._connections == []


def test_worker_serializes_decimal_temporal_scalars_and_missing_values(workspace):
    w = workspace
    saved = w.results.save(
        columns=["amount"],
        rows=[{"amount": 10}],
        thread_id=w.thread,
        source_id="test",
    )
    code = """
from decimal import Decimal
import pandas as pd
s = pd.Series([1, 2], index=pd.Index(["a", "b"], name="value"))
df = pd.DataFrame({
    "ts": [pd.Timestamp("2026-01-01"), pd.NaT],
    "flag": pd.Series([True, pd.NA], dtype="boolean"),
    "dec": [Decimal("12.50"), Decimal("0.25")],
})
analysis_outputs = {
    "dec_scalar": Decimal("99.95"),
    "ts_scalar": pd.Timestamp("2026-03-15"),
    "na_scalar": pd.NA,
    "nat_scalar": pd.NaT,
    "series_out": s,
    "table_out": df,
}
"""
    result = execute_python(
        datasets={"d": saved.parquet_path},
        inputs={"d": saved.result_id},
        code=code,
        artifact_dir=w.storage.artifacts,
        result_store=w.results,
        thread_id=w.thread,
        source_id="test",
        limits=PythonExecutionLimits(),
        attempt=1,
    )
    by_name = {o.name: o for o in result.outputs}
    assert by_name["dec_scalar"].value == 99.95
    assert by_name["ts_scalar"].value == "2026-03-15T00:00:00"
    assert by_name["na_scalar"].value is None
    assert by_name["nat_scalar"].value is None
    assert by_name["table_out"].rows[1]["ts"] is None
    assert by_name["table_out"].rows[1]["flag"] is None
    assert by_name["table_out"].rows[0]["dec"] == 12.5


def test_assignment_middleware_auto_saves_partial_python_on_budget_exit(workspace):
    w = workspace
    saved = w.results.save(
        columns=["x"],
        rows=[{"x": 1}, {"x": 3}],
        thread_id=w.thread,
        source_id="test",
    )
    w.runs.begin_assignment(w.run, "assign-budget", "data-analysis", "Compute mean")
    exec_res = execute_python(
        datasets={"d": saved.parquet_path},
        inputs={"d": saved.result_id},
        code="analysis_outputs={'mean': 2.0}; output_datasets={'derived': datasets['d'].assign(y=2)}",
        artifact_dir=w.storage.artifacts,
        result_store=w.results,
        thread_id=w.thread,
        source_id="test",
        limits=PythonExecutionLimits(),
        attempt=1,
    ).model_copy(update={"assignment_id": "assign-budget"})
    w.runs.record_python_execution(w.run, exec_res)

    mw = AssignmentMiddleware(
        w.runs, "data-analysis", analyses=w.analyses, source_id="test"
    )
    out = mw.after_agent(
        {"run_id": w.run, "thread_id": w.thread, "assignment_id": "assign-budget"},
        runtime=None,
    )
    receipt = out["structured_response"]
    assert receipt["outcome"] == "partial"
    assert receipt["analysis_id"]
    assert receipt["final_result_ids"] == list(exec_res.output_datasets.values())
    persisted = w.analyses.get(receipt["analysis_id"], w.thread, source_id="test")
    assert persisted.analysis.outcome == "partial"


def test_financial_cyclic_schema_shortest_path_and_semantic_sql_improvements():
    root = Path(__file__).resolve().parents[1]
    fin_catalog = load_semantic_catalog(
        root / "semantic" / "financial.osi.yaml", dialect="sqlite"
    ).catalog
    assert fin_catalog is not None

    ctx = build_semantic_context(
        fin_catalog,
        source_id="financial",
        dialect="sqlite",
        include_physical=True,
        dataset_names=["accounts", "districts"],
    )
    assert ctx["definitions_complete"] is True
    assert not ctx["blocking_issues"]
    assert [r["name"] for r in ctx["relationships"]] == ["accounts_to_districts"]

    chinook = load_semantic_catalog(
        root / "semantic" / "chinook.osi.yaml", dialect="sqlite"
    ).catalog
    assert chinook is not None

    # EXISTS (SELECT * ...), parenthesized ON, commutative multiplication, and window sum
    validate_semantic_sql(
        "SELECT i.Total FROM Invoice i WHERE EXISTS (SELECT * FROM Customer c WHERE (c.CustomerId = i.CustomerId))",
        chinook,
    )
    validate_semantic_sql(
        "SELECT SUM(il.Quantity * il.UnitPrice) AS rev FROM InvoiceLine il JOIN Invoice i ON (il.InvoiceId = i.InvoiceId)",
        chinook,
        metric_names=["line_revenue"],
    )
    validate_semantic_sql(
        "SELECT i.InvoiceId, SUM(c.SupportRepId) OVER (PARTITION BY c.CustomerId) AS win_sum FROM Customer c JOIN Invoice i ON c.CustomerId = i.CustomerId",
        chinook,
    )


def test_case_insensitive_saved_sql_and_binary_nan_dataset_safety(workspace):
    w = workspace
    table = pa.table(
        {
            "id": [1, 2],
            "val": [1.5, float("nan")],
            "payload": pa.array([b"\xff\xfe", b"ok"], type=pa.binary()),
        }
    )
    saved = w.results.save_batches(
        table.to_batches(),
        thread_id=w.thread,
        source_id="test",
        purpose="Binary and NaN test",
    )
    val_prof = next(c for c in saved.profile.columns if c.name == "val")
    assert val_prof.maximum == 1.5

    w.runs.begin_assignment(w.run, "sql-1", "text-to-sql", "Case test")
    tool = create_query_saved_results_tool(w.results, w.runs, source_id="test")
    res = tool.func(
        query="WITH Monthly AS (SELECT id FROM SALES) SELECT * FROM monthly",
        bindings={"sales": saved.result_id},
        purpose="Case-insensitive alias & CTE",
        runtime=SimpleNamespace(
            state={
                "thread_id": w.thread,
                "run_id": w.run,
                "source_id": "test",
                "assignment_id": "sql-1",
                "question": "test",
            },
            tool_call_id="c-case",
        ),
    )
    assert res["row_count"] == 2


def test_excel_numeric_year_headers_and_extended_upload_types(test_settings):
    book = Workbook()
    ws = book.active
    ws.title = "Pivoted"
    ws.append(["Region", 2024, 2025])
    ws.append(["North", 100, 125])
    buf = BytesIO()
    book.save(buf)

    table, _ = read_excel_table(
        buf.getvalue(),
        ExcelSelection(sheet="Pivoted", cell_range="A1:C2"),
        test_settings,
    )
    assert table.column_names == ["Region", "2024", "2025"]

    services = Services(settings=test_settings)
    csv_bytes = b"price,ts\n19.99,2026-04-01T12:30:00Z\n"
    up = stage_upload(services, csv_bytes, "prices.csv")
    confirmed = confirm_upload(
        services,
        up.thread_id,
        UploadReview(types={"price": "decimal", "ts": "timestamp_iso"}),
        upload_id=up.upload_id,
    )
    out_schema = pq.read_schema(
        services.results.get(confirmed.result_id, up.thread_id).parquet_path
    )
    assert pa.types.is_decimal(out_schema.field("price").type)
    assert pa.types.is_timestamp(out_schema.field("ts").type)


def test_dashboard_latest_target_and_paused_recovery(workspace):
    w = workspace
    dashboards = DashboardStore(w.storage)
    for idx, title in enumerate(("Oldest Dashboard", "Newest Dashboard"), 1):
        rid = w.runs.create(w.thread, "test", f"Q{idx}")
        rep = w.reports.save(
            thread_id=w.thread,
            source_id="test",
            spec=ReportSpec(title=title, blocks=[{"type": "narrative", "body": "ok"}]),
            html="<html><body>ok</body></html>",
            input_result_ids=[],
            input_analysis_ids=[],
        )
        dashboards.create_candidate(
            DashboardSpec(title=title, components=[TextComponent(id="t1", body="Note")]),
            thread_id=w.thread,
            source_id="test",
            run_id=rid,
            question=f"Q{idx}",
        )
        dashboards.finalize_for_run(rid, rep.report_id)

    update_tool = create_update_dashboard_view_tool(
        w.results, w.analyses, w.runs, w.reports, dashboards, source_id="test"
    )
    updated = update_tool.func(
        title="Renamed Latest",
        runtime=SimpleNamespace(
            state={
                "thread_id": w.thread,
                "run_id": w.run,
                "source_id": "test",
                "question": "Rename",
            },
            tool_call_id="upd-1",
        ),
    )
    assert updated["ok"] is True
    listed = dashboards.list_for_conversation(w.thread, source_id="test")
    assert listed[0].spec.title == "Renamed Latest"
    assert listed[1].spec.title == "Oldest Dashboard"

    # Paused action preserves resumable lock; failed action recovery clears active lock
    paused_run = w.runs.create(w.thread, "test", "Paused filter")
    w.runs.pause(paused_run)
    paused_action = DashboardActionRecord(
        action_id="act-paused",
        dashboard_id=listed[0].dashboard_id,
        revision_id=listed[0].revision_id,
        request_id="req-paused",
        request_hash="abc",
        action=DashboardAction(
            action="refresh",
            expected_revision=listed[0].revision_id,
            request_id="req-paused",
        ),
        run_id=paused_run,
        status="running",
        created_at=datetime.now(timezone.utc),
    )
    failed_run = w.runs.create(w.thread, "test", "Failed filter")
    w.runs.fail(failed_run, "Query failed")
    failed_action = DashboardActionRecord(
        action_id="act-failed",
        dashboard_id=listed[1].dashboard_id,
        revision_id=listed[1].revision_id,
        request_id="req-failed",
        request_hash="def",
        action=DashboardAction(
            action="refresh",
            expected_revision=listed[1].revision_id,
            request_id="req-failed",
        ),
        run_id=failed_run,
        status="running",
        created_at=datetime.now(timezone.utc),
    )
    w.storage.put("dashboard_actions", paused_action.action_id, paused_action)
    w.storage.put("dashboard_actions", failed_action.action_id, failed_action)
    dashboards.recover(w.runs)
    assert (
        w.storage.get("dashboard_actions", "act-paused", DashboardActionRecord).status
        == "running"
    )
    assert (
        w.storage.get("dashboard_actions", "act-failed", DashboardActionRecord).status
        == "failed"
    )


def test_null_metric_report_month_end_forecast_date32_and_diagnostics(workspace):
    w = workspace
    null_res = w.results.save(
        columns=["total"],
        rows=[{"total": None}],
        thread_id=w.thread,
        source_id="test",
    )
    html = render_report(
        ReportSpec.model_validate(
            {
                "title": "Empty Sum",
                "blocks": [
                    {
                        "type": "metrics",
                        "metrics": [
                            {
                                "label": "Revenue",
                                "result_id": null_res.result_id,
                                "column": "total",
                            }
                        ],
                    }
                ],
            }
        ),
        results={null_res.result_id: null_res},
        analyses={},
        generated_at=datetime.now(timezone.utc),
    )
    assert "—" in html

    # Month-end regular forecast evaluation
    dates = pd.date_range("2025-01-31", periods=6, freq="ME")
    pred_table = pa.table(
        {
            "period": pa.array([d.date() for d in dates], type=pa.date32()),
            "actual": [10.0, 12.0, 14.0, 16.0, None, None],
            "cand": [10.0, 12.0, 13.5, 15.5, 18.0, 20.0],
            "base": [10.0, 10.0, 12.0, 12.0, 16.0, 16.0],
        }
    )
    pred_saved = w.results.save_batches(
        pred_table.to_batches(),
        thread_id=w.thread,
        source_id="test",
        kind="python",
    )
    ev = evaluate_forecast(
        ForecastEvaluationRequest(
            predictions_result_id=pred_saved.result_id,
            time_column="period",
            actual_column="actual",
            candidate_column="cand",
            baseline_column="base",
            candidate_method="ETS",
            baseline_method="Naive",
            frequency="monthly",
            training_start=date(2025, 1, 31),
            training_end=date(2025, 2, 28),
            holdout_start=date(2025, 3, 31),
            holdout_end=date(2025, 4, 30),
            forecast_origin=date(2025, 4, 30),
            horizon=2,
        ),
        results=w.results,
        thread_id=w.thread,
        source_id="test",
    )
    assert ev.evaluation_sample_size == 2
    assert ev.training_count == 2
    assert ev.forecast_start == date(2025, 5, 31)

    # Parquet date32 object Series in explore_dataset & evaluate_prediction
    df_dates = pd.DataFrame(
        {
            "dt": [date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 4)],
            "y": [1.0, 2.0, 3.0, 4.0],
        }
    )
    explored = explore_dataset(df_dates, date_column="dt", frequency="D")
    assert len(explored["overview"]) == 1
    with pytest.raises(ValueError, match="Convert date features"):
        evaluate_prediction(
            df_dates,
            target="y",
            features=["dt"],
            task="regression",
            split="random",
            feature_availability="known",
        )

    # check_diagnostics rejects bool vs int mismatch
    with pytest.raises(AssertionError):
        check_diagnostics(1, True)

    # _parse_iso_date handles full ISO timestamps safely
    assert _parse_iso_date("2026-05-01T00:00:00Z") == date(2026, 5, 1)

    # Pre-cancelled query raises immediately
    ev_cancel = Event()
    ev_cancel.set()
    with pytest.raises(InterruptedError):
        with cancellable_query(SimpleNamespace(interrupt=lambda: None), ev_cancel, 5):
            pass

    # Leading-zero US ZIP normalization check without network
    resolver = USLocationResolver()
    resolver._nominatim = SimpleNamespace(
        query_postal_code=lambda code: {"latitude": 42.35, "longitude": -71.06}
        if code == "02110"
        else {}
    )
    assert resolver.resolve_zip(2110) is not None
    assert resolver.resolve_zip("02110-1301") is not None

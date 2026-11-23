"""Comprehensive tests covering Waves 1–3 agent, schema, persistence, and scaling optimizations."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import ToolException

from data_analytics_agent import coordinator, source_routing
from data_analytics_agent.agents.data_analysis.runner import (
    PythonExecutionLimits,
    execute_python,
    resolve_workflow_sources,
)
from data_analytics_agent.agents.text_to_sql.agent import build_text_to_sql_subagent
from data_analytics_agent.api import Services
from data_analytics_agent.config import Settings
from data_analytics_agent.coordinator import ToolScopeMiddleware
from data_analytics_agent.dashboard.schemas import DashboardSpec, TextComponent
from data_analytics_agent.documents import create_document_tools, stage_document
from data_analytics_agent.execution_budget import (
    _PARTIAL_INSTRUCTION,
    _PresentationModelLimit,
)
from data_analytics_agent.handoff import AssignmentMiddleware
from data_analytics_agent.run_manager import RunManager
from data_analytics_agent.schemas import (
    ActivityTool,
    ChatTurn,
    CoordinatorResponse,
    FinalAnswer,
    RunStatus,
)
from data_analytics_agent.semantic_tools import create_lookup_values_tool
from data_analytics_agent.ui_events import attach_run_events

ROOT = Path(__file__).resolve().parents[1]


class _FakeModel(BaseChatModel):
    model_name: str = "fake-wave-model"

    @property
    def _llm_type(self) -> str:
        return "fake-wave"

    def _get_ls_params(self, stop=None, **kwargs):
        del stop, kwargs
        return {"ls_provider": "openai"}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        del messages, stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


def test_text_to_sql_omits_discovery_tools_when_catalog_inline(test_settings):
    services = Services(settings=test_settings)
    source = services.source("test")
    catalog = services.semantic_catalog_for_source("test")
    backend = services.backend_for_source("test")

    spec = build_text_to_sql_subagent(
        source=source,
        semantic_catalog=catalog,
        backend=backend,
        result_store=services.results,
        run_store=services.runs,
        model=_FakeModel(),
        permissions=[],
        require_approval=False,
    )
    tool_names = {t.name for t in spec["tools"]}
    assert "execute_sql" in tool_names
    assert "lookup_values" in tool_names
    assert "get_semantic_context" not in tool_names
    assert "browse_semantic_model" not in tool_names
    assert "role_queries" not in spec["system_prompt"]


def test_source_router_uses_low_reasoning_and_caches_model(monkeypatch):
    calls = []

    def fake_build(settings, model=None, *, reasoning_effort=None, prompt_cache_key=None):
        del settings, model
        calls.append((reasoning_effort, prompt_cache_key))
        return _FakeModel()

    monkeypatch.setattr(source_routing, "_build_chat_model", fake_build)
    monkeypatch.setattr(source_routing, "_DEFAULT_BUILD_CHAT_MODEL", fake_build)
    source_routing._ROUTER_MODEL_CACHE.clear()

    settings = Settings(model_provider="openai", model="gpt-5.6-luna")
    first = source_routing._router_model(settings)
    second = source_routing._router_model(settings)
    assert first is second
    assert calls == [("low", "daa:source-router")]


def test_lookup_values_and_document_tools_raise_tool_exception(test_settings):
    services = Services(settings=test_settings)
    source = services.source("test")
    catalog = services.semantic_catalog_for_source("test")
    backend = services.backend_for_source("test")
    thread = services.conversations.create("test")
    run = services.runs.create(thread, "test", "Lookup test")
    runtime = SimpleNamespace(
        state={
            "thread_id": thread,
            "run_id": run,
            "source_id": "test",
            "question": "Lookup test",
            "assignment_id": "a1",
        },
        tool_call_id="c1",
    )

    lookup = create_lookup_values_tool(
        catalog, source, backend, services.results, services.runs
    )
    assert lookup.handle_tool_error is True
    with pytest.raises(ToolException, match="Unknown logical dataset"):
        lookup.func(dataset_name="nonexistent_ds", field_name="name", runtime=runtime)

    doc_content = ("\n".join(f"Line {i}: sample text" for i in range(1, 61))).encode()
    doc = stage_document(services, doc_content, "notes.txt")
    doc_tools = {
        t.name: t
        for t in create_document_tools(services.storage, source_id=doc.source_id)
    }
    assert doc_tools["read_document"].handle_tool_error is True
    assert doc_tools["search_documents"].handle_tool_error is True

    doc_runtime = SimpleNamespace(
        state={
            "thread_id": doc.thread_id,
            "run_id": "r-doc",
            "source_id": doc.source_id,
            "question": "Read notes",
        }
    )
    # Up to 50 lines allowed
    page = doc_tools["read_document"].func(
        document_id=doc.document_id, runtime=doc_runtime, start_line=1, line_count=35
    )
    assert len(page["lines"]) == 35
    # Out-of-bounds raises ToolException, not raw ValueError
    with pytest.raises(ToolException, match="line_count 1–50"):
        doc_tools["read_document"].func(
            document_id=doc.document_id, runtime=doc_runtime, line_count=99
        )
    with pytest.raises(ToolException, match="nonempty search term"):
        doc_tools["search_documents"].func(query="   ", runtime=doc_runtime)


async def test_data_backed_coordinator_response_auto_reports_without_failing(workspace):
    w = workspace
    saved = w.results.save(
        columns=["total"],
        rows=[{"total": 42}],
        thread_id=w.thread,
        source_id="test",
        purpose="Total metric",
    )

    class DirectResponseGraph:
        async def ainvoke(self, agent_input, *, config):
            del agent_input, config
            return {
                "structured_response": CoordinatorResponse(
                    answer="Total is 42.",
                    result_ids=[saved.result_id],
                )
            }

    mgr = RunManager(
        conversations=w.conversations,
        runs=w.runs,
        results=w.results,
        analyses=w.analyses,
        reports=w.reports,
        agent=DirectResponseGraph(),
    )
    await mgr.start(w.run)
    run = w.runs.get(w.run)
    assert run.status == RunStatus.COMPLETED, run.error
    assert run.answer.report is not None
    assert run.findings is not None


def test_assignment_middleware_nudges_data_analysis_once_on_text_exit(workspace):
    w = workspace
    w.runs.begin_assignment(w.run, "assign-1", "data-analysis", "Analyze trends")
    mw = AssignmentMiddleware(w.runs, "data-analysis")
    state = {
        "run_id": w.run,
        "assignment_id": "assign-1",
        "messages": [AIMessage(content="Here is my text-only summary.")],
    }
    first = mw.after_model(state, runtime=None)
    assert first is not None
    assert first["jump_to"] == "model"
    assert first["finish_nudge_count"] == 1
    assert "finish_analysis" in first["messages"][0].content

    # Second text-only exit after nudge does not loop forever
    state["finish_nudge_count"] = 1
    assert mw.after_model(state, runtime=None) is None


def test_presentation_model_limit_does_not_repeat_partial_instruction(workspace):
    w = workspace
    w.runs.exhaust_analysis(w.run, "Budget hit")
    limiter = _PresentationModelLimit(
        runs=w.runs, coordinator=True, thread_limit=1, exit_behavior="error"
    )
    first = limiter.before_model({"run_id": w.run, "messages": []}, runtime=None)
    assert first is not None
    assert first["messages"][0].content == _PARTIAL_INSTRUCTION
    assert "auto_report=True" in _PARTIAL_INSTRUCTION

    # Subsequent model turn with instruction already present must not duplicate it
    second = limiter.before_model(
        {
            "run_id": w.run,
            "messages": [HumanMessage(content=_PARTIAL_INSTRUCTION)],
        },
        runtime=None,
    )
    assert second is None


def test_workflow_sources_content_addressed_and_env_versions_cached(workspace):
    w = workspace
    saved = w.results.save(
        columns=["x"],
        rows=[{"x": 1}, {"x": 2}],
        thread_id=w.thread,
        source_id="test",
    )
    execution = execute_python(
        datasets={"d": saved.parquet_path},
        inputs={"d": saved.result_id},
        code="analysis_outputs = {'n': len(datasets['d'])}",
        artifact_dir=w.storage.artifacts,
        result_store=w.results,
        thread_id=w.thread,
        source_id="test",
        limits=PythonExecutionLimits(),
        attempt=1,
    )
    assert execution.workflow_bundle_sha256
    assert execution.workflow_sources == {}
    assert "pandas" in execution.runtime_versions
    assert "python" in execution.runtime_versions

    # Persisted bundle hydrates full sources on demand
    hydrated = resolve_workflow_sources(execution, w.storage)
    assert "exploration.py" in hydrated
    assert "_calendar.py" in hydrated

    w.runs.record_python_execution(w.run, execution)
    raw_run = w.storage.get("runs", w.run, dict)
    assert raw_run["python_executions"][0]["workflow_sources"] == {}
    assert w.runs.get_python_execution(w.run)[0].workflow_sources["exploration.py"]


def test_append_only_run_events_and_vectorized_profiling(workspace):
    w = workspace
    w.runs.record_tool_start(
        w.run,
        "inv-1",
        agent="text-to-sql",
        label="Execute sql",
        tool=ActivityTool(call_id="c1", invocation_id="inv-1", name="execute_sql"),
    )
    w.runs.record_tool_finish(
        w.run,
        "inv-1",
        agent="text-to-sql",
        label="Execute sql",
        phase="completed",
        failed=False,
        tool=ActivityTool(call_id="c1", invocation_id="inv-1", name="execute_sql"),
    )
    # Run metadata row stores compact empty events; run_events table holds them
    raw_run = w.storage.get("runs", w.run, dict)
    assert raw_run["events"] == []
    assert len(w.runs.get(w.run).events) == 2

    # Completing turn strips duplicate activities from conversations row but hydrates on get()
    w.runs.complete(w.run, FinalAnswer(answer="Done"))
    w.conversations.complete_run(
        w.thread,
        w.run,
        ChatTurn(
            run_id=w.run,
            user_message="Hi",
            answer=FinalAnswer(answer="Done"),
            activities=w.runs.get(w.run).events,
        ),
    )
    raw_conv = w.storage.get("conversations", w.thread, dict)
    assert raw_conv["turns"][0]["activities"] == []
    assert len(w.conversations.get(w.thread).turns[0].activities) == 2

    # Vectorized profiling handles sparse columns accurately
    rows = [{"id": i, "sparse": None if i < 120 else f"val-{i}"} for i in range(130)]
    saved = w.results.save(
        columns=["id", "sparse"], rows=rows, thread_id=w.thread, source_id="test"
    )
    sparse_profile = next(c for c in saved.profile.columns if c.name == "sparse")
    assert sparse_profile.null_count == 120
    assert sparse_profile.non_null_count == 10
    assert sparse_profile.distinct_count == 10
    assert sparse_profile.physical_kind.value == "text"


def test_tool_scope_middleware_gates_unavailable_tools_and_cache_retention(
    test_settings, monkeypatch
):
    services = Services(settings=test_settings)
    thread = services.conversations.create("test")
    run1 = services.runs.create(thread, "test", "Turn 1")
    mw = ToolScopeMiddleware(
        storage=services.storage,
        conversations=services.conversations,
        dashboards=services.dashboards,
        source_id="test",
    )

    dummy_tools = [
        SimpleNamespace(name=n)
        for n in (
            "task",
            "list_documents",
            "read_document",
            "search_documents",
            "update_dashboard_view",
            "revise_report_title",
            "publish_findings",
        )
    ]

    class FakeReq:
        def __init__(self, state, tools):
            self.state = state
            self.tools = tools

        def override(self, *, tools):
            return FakeReq(self.state, tools)

    req1 = FakeReq({"run_id": run1, "thread_id": thread}, dummy_tools)
    seen = []
    mw.wrap_model_call(req1, lambda r: seen.append([t.name for t in r.tools]))
    assert seen[-1] == ["task", "publish_findings"]

    # After saving a dashboard in the thread, a new run exposes update_dashboard_view
    spec = DashboardSpec(
        title="Sales",
        components=[TextComponent(id="note", body="Summary")],
    )
    rev = services.dashboards.create_candidate(
        spec,
        thread_id=thread,
        source_id="test",
        run_id=run1,
        question="Sales",
    )
    services.dashboards.finalize_for_run(run1, "rep-1")
    assert rev.dashboard_id
    run2 = services.runs.create(thread, "test", "Turn 2")
    req2 = FakeReq({"run_id": run2, "thread_id": thread}, dummy_tools)
    mw.wrap_model_call(req2, lambda r: seen.append([t.name for t in r.tools]))
    assert "update_dashboard_view" in seen[-1]
    assert "list_documents" not in seen[-1]

    # PROMPT_CACHE_RETENTION passes through to OpenAI model_kwargs
    captured = {}

    def fake_init(model, *, model_provider, **options):
        captured.update(options)
        return _FakeModel()

    monkeypatch.setattr(coordinator, "init_chat_model", fake_init)
    coordinator._build_chat_model(
        Settings(
            model_provider="openai",
            model="gpt-5.6-luna",
            prompt_cache_retention="24h",
        ),
        prompt_cache_key="daa:test:coordinator",
    )
    assert captured["model_kwargs"] == {
        "prompt_cache_key": "daa:test:coordinator",
        "prompt_cache_retention": "24h",
    }


async def test_checkpoint_pruning_turn_compaction_and_push_sse(workspace):
    w = workspace
    deleted = []

    class TrackingCheckpointer:
        async def adelete_thread(self, thread_id):
            deleted.append(thread_id)

    seen_inputs = []

    class CaptureGraph:
        async def ainvoke(self, agent_input, *, config):
            del config
            seen_inputs.append(agent_input)
            return {"structured_response": CoordinatorResponse(answer="x" * 900)}

    mgr = RunManager(
        conversations=w.conversations,
        runs=w.runs,
        results=w.results,
        analyses=w.analyses,
        reports=w.reports,
        agent=CaptureGraph(),
        checkpointer_resolver=lambda: TrackingCheckpointer(),
        checkpoint_retention_runs=2,
    )

    # Complete 5 runs: turns 1 & 2 should be compacted by turn 5, and oldest checkpoints pruned
    run_ids = [w.run]
    await mgr.start(w.run)
    for i in range(4):
        rid = w.runs.create(w.thread, "test", f"Question {i + 2}")
        run_ids.append(rid)
        w.conversations.begin_run(w.thread, rid)
        await mgr.start(rid)

    # Retention=2 -> after 5 completed runs, the 3 oldest run_ids were pruned
    assert set(run_ids[:3]) <= set(deleted)
    assert run_ids[-1] not in deleted
    assert run_ids[-2] not in deleted

    # On run 5, turn 1 (oldest) is compacted (<700 chars + "[compacted]"), turn 4 is full (900 chars)
    run5_msgs = seen_inputs[-1]["messages"]
    assistant_msgs = [
        json.loads(m["content"]) for m in run5_msgs if m["role"] == "assistant"
    ]
    assert "[compacted]" in assistant_msgs[0]["answer"]
    assert len(assistant_msgs[-1]["answer"]) == 900

    # Push-based SSE wakes in <<500ms on event addition
    live_run = w.runs.create(w.thread, "test", "Live SSE")
    w.runs.start_active(live_run)

    class Conn:
        async def is_disconnected(self):
            return False

    fake_services = SimpleNamespace(
        _lock=w.runs._lock,
        deleting_conversations=set(),
        conversations=w.conversations,
        runs=w.runs,
    )
    stream = attach_run_events(fake_services, Conn(), w.runs.get(live_run), 0)
    await anext(stream)  # RUN_STARTED
    await anext(stream)  # initial STATE_SNAPSHOT

    async def trigger_soon():
        await asyncio.sleep(0.03)
        w.runs.add_event(
            live_run,
            "tool",
            "Execute sql",
            phase="completed",
            tool=ActivityTool(name="execute_sql"),
        )
        w.runs.complete(live_run, FinalAnswer(answer="Done"))

    t0 = time.monotonic()
    producer = asyncio.create_task(trigger_soon())
    chunks = [chunk async for chunk in stream]
    await producer
    elapsed = time.monotonic() - t0
    assert any("analytics.activity" in c for c in chunks)
    # Must wake well below the old 500ms poll interval
    assert elapsed < 0.35

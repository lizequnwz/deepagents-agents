"""Tests validating LangChain / DeepAgents harness best-practice improvements."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace

from deepagents.backends import StateBackend
from deepagents.middleware.filesystem import _check_fs_permission
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from data_analytics_agent import coordinator
from data_analytics_agent.agents.data_analysis.agent import build_data_analysis_subagent
from data_analytics_agent.api import Services
from data_analytics_agent.config import Settings
from data_analytics_agent.delegation import DelegationMiddleware
from data_analytics_agent.run_manager import RunManager
from data_analytics_agent.schemas import CoordinatorResponse, RunStatus

ROOT = Path(__file__).resolve().parents[1]


class _DummyModel(BaseChatModel):
    model_name: str = "custom-test-model"
    ls_provider_name: str = "openai"

    @property
    def _llm_type(self) -> str:
        return "dummy-harness-test"

    def _get_ls_params(self, stop=None, **kwargs):
        del stop, kwargs
        return {"ls_provider": self.ls_provider_name}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        del messages, stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


def test_agents_md_inlined_and_todo_and_permissions_configured(
    test_settings, monkeypatch
):
    shutil.copy(ROOT / "AGENTS.md", test_settings.project_root / "AGENTS.md")
    shutil.copytree(ROOT / "skills", test_settings.project_root / "skills")
    services = Services(settings=test_settings)

    captured = {}

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return kwargs

    monkeypatch.setattr(coordinator, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(
        coordinator,
        "_build_chat_model",
        lambda *args: _DummyModel(),
    )

    coordinator.build_agent(
        test_settings,
        services.results,
        services.runs,
        source=services.source("test"),
        semantic_catalog=services.semantic_catalog_for_source("test"),
        backend=services.backend_for_source("test"),
    )

    # AGENTS.md is authoritative static system_prompt, not MemoryMiddleware
    assert "memory" not in captured
    assert "# Coordinator policy" in captured["system_prompt"]
    assert "<memory_guidelines>" not in captured["system_prompt"]

    # TodoListMiddleware strips redundant system_prompt and uses concise description
    todo_mw = next(
        m for m in captured["middleware"] if isinstance(m, TodoListMiddleware)
    )
    assert todo_mw.system_prompt == ""
    assert len(todo_mw.tool_description) < 500

    # FilesystemPermission allows read on evicted tool results & history, denies host/writes
    perms = captured["permissions"]
    assert _check_fs_permission(perms, "read", "/large_tool_results/call_abc") == "allow"
    assert _check_fs_permission(perms, "read", "/conversation_history/run1.md") == "allow"
    assert (
        _check_fs_permission(
            perms, "read", "/project/skills/dashboards/dashboard-design/SKILL.md"
        )
        == "allow"
    )
    assert _check_fs_permission(perms, "write", "/large_tool_results/call_abc") == "deny"
    assert _check_fs_permission(perms, "read", "/project/data_sources.yaml") == "deny"
    assert _check_fs_permission(perms, "read", "/etc/passwd") == "deny"


def test_harness_profile_key_handles_bedrock_colons_and_is_idempotent(monkeypatch):
    bedrock_model = _DummyModel(
        model_name="anthropic.claude-3-5-sonnet-20241022-v2:0",
        ls_provider_name="amazon_bedrock",
    )
    settings = Settings(
        model_provider="bedrock_converse",
        model="anthropic.claude-3-5-sonnet-20241022-v2:0",
    )
    key = coordinator._model_harness_profile_key(bedrock_model, settings)
    assert key == "amazon_bedrock"
    assert key.count(":") <= 1

    calls = []
    real_register = coordinator.register_harness_profile

    def tracked_register(k, profile):
        calls.append(k)
        return real_register(k, profile)

    monkeypatch.setattr(coordinator, "register_harness_profile", tracked_register)
    monkeypatch.setattr(coordinator, "_REGISTERED_HARNESS_PROFILE_KEYS", set())

    coordinator._configure_harness_profile(bedrock_model, settings)
    coordinator._configure_harness_profile(bedrock_model, settings)
    assert calls == ["amazon_bedrock"]


async def test_delegation_middleware_isolates_concurrent_runs():
    middleware = DelegationMiddleware(runs=None, parallel_analyses=2)

    # Two different runs calling text-to-sql must run concurrently (no cross-user lock)
    both_entered = asyncio.Event()
    entered = 0

    async def handler(request):
        nonlocal entered
        entered += 1
        if entered == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=1.0)
        return request.state["run_id"]

    req_a = SimpleNamespace(
        tool_call={"name": "task", "args": {"subagent_type": "text-to-sql"}, "id": "1"},
        state={"run_id": "run-a", "messages": []},
    )
    req_b = SimpleNamespace(
        tool_call={"name": "task", "args": {"subagent_type": "text-to-sql"}, "id": "2"},
        state={"run_id": "run-b", "messages": []},
    )
    results = await asyncio.gather(
        middleware.awrap_tool_call(req_a, handler),
        middleware.awrap_tool_call(req_b, handler),
    )
    assert results == ["run-a", "run-b"]

    # Two text-to-sql calls in the SAME run must still serialize strictly (capacity=1)
    active = 0
    max_active = 0

    async def serial_handler(_request):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return "done"

    req_same_1 = SimpleNamespace(
        tool_call={"name": "task", "args": {"subagent_type": "text-to-sql"}, "id": "3"},
        state={"run_id": "run-same", "messages": [], "todos": [{"content": "x", "status": "in_progress"}]},
    )
    req_same_2 = SimpleNamespace(
        tool_call={"name": "task", "args": {"subagent_type": "text-to-sql"}, "id": "4"},
        state={"run_id": "run-same", "messages": [], "todos": [{"content": "x", "status": "in_progress"}]},
    )
    await asyncio.gather(
        middleware.awrap_tool_call(req_same_1, serial_handler),
        middleware.awrap_tool_call(req_same_2, serial_handler),
    )
    assert max_active == 1


def test_data_analysis_subagent_preloads_core_skill(test_settings):
    services = Services(settings=test_settings)
    spec = build_data_analysis_subagent(
        source=services.source("test"),
        result_store=services.results,
        run_store=services.runs,
        analysis_store=services.analyses,
        execution_limits=test_settings.python_execution_limits(),
        model=_DummyModel(),
        permissions=[],
        require_approval=False,
        project_root=ROOT,
    )
    assert "skills" not in spec
    assert "Core data-analysis skill (preloaded;" in spec["system_prompt"]
    assert "/project/skills/analysis/data-analysis/references/practical-workflows.md" in spec["system_prompt"]
    assert "# Analyze iteratively" in spec["system_prompt"]
    assert "\nname: data-analysis\n" not in spec["system_prompt"]


def test_role_models_apply_reasoning_tiering_and_prompt_cache_keys(monkeypatch):
    captured = []

    def fake_init_chat_model(model, *, model_provider, **options):
        captured.append((model, model_provider, options))
        return _DummyModel(model_name=model, ls_provider_name=model_provider)

    monkeypatch.setattr(coordinator, "init_chat_model", fake_init_chat_model)
    settings = Settings(
        model_provider="openai",
        model="gpt-5.6-luna",
        coordinator_reasoning_effort="low",
        specialist_reasoning_effort="medium",
    )

    coordinator._build_role_model(
        settings, None, role="coordinator", source_id="chinook"
    )
    coordinator._build_role_model(
        settings, None, role="text-to-sql", source_id="chinook"
    )
    coordinator._build_role_model(
        settings, None, role="data-analysis", source_id="chinook"
    )

    assert len(captured) == 3
    assert captured[0][2]["reasoning_effort"] == "low"
    assert captured[0][2]["model_kwargs"] == {
        "prompt_cache_key": "daa:chinook:coordinator"
    }
    assert captured[1][2]["reasoning_effort"] == "medium"
    assert captured[1][2]["model_kwargs"] == {
        "prompt_cache_key": "daa:chinook:text-to-sql"
    }
    assert captured[2][2]["reasoning_effort"] == "medium"
    assert captured[2][2]["model_kwargs"] == {
        "prompt_cache_key": "daa:chinook:data-analysis"
    }

    # Verify ChatOpenAI preserves prompt_cache_key in default request params
    client = ChatOpenAI(
        model="gpt-5.6-luna",
        api_key="test-key-no-network",
        use_responses_api=True,
        reasoning_effort="low",
        model_kwargs={"prompt_cache_key": "daa:chinook:coordinator"},
    )
    assert client._default_params["prompt_cache_key"] == "daa:chinook:coordinator"
    assert client._default_params["reasoning_effort"] == "low"


def test_summarization_override_applies_only_when_profile_missing():
    settings = Settings(model_max_input_tokens=100_000)
    backend = StateBackend()

    no_profile = _DummyModel(profile=None)
    override = coordinator._summarization_override(no_profile, backend, settings)
    assert len(override) == 1
    assert isinstance(override[0], SummarizationMiddleware)
    assert override[0]._lc_helper.trigger == ("tokens", 75_000)
    assert override[0]._truncate_args_trigger == ("tokens", 50_000)

    with_profile = _DummyModel(profile={"max_input_tokens": 200_000})
    assert coordinator._summarization_override(with_profile, backend, settings) == []


async def test_run_manager_prefers_stable_ainvoke_and_handles_interrupts(workspace):
    w = workspace

    class AinvokeGraph:
        def __init__(self, responses):
            self._responses = iter(responses)
            self.ainvoke_calls = 0

        async def ainvoke(self, agent_input, *, config):
            del agent_input, config
            self.ainvoke_calls += 1
            return next(self._responses)

        async def astream_events(self, *args, **kwargs):
            raise AssertionError("RunManager must prefer ainvoke over v3 astream_events")

    interrupt_obj = SimpleNamespace(
        id="clarify-1",
        value={
            "kind": "clarification",
            "question": "Which fiscal year?",
            "choices": ["2025", "2026"],
        },
    )
    graph = AinvokeGraph(
        [
            {"__interrupt__": (interrupt_obj,)},
            {"structured_response": CoordinatorResponse(answer="FY 2026 selected.")},
        ]
    )
    mgr = RunManager(
        conversations=w.conversations,
        runs=w.runs,
        results=w.results,
        analyses=w.analyses,
        reports=w.reports,
        agent=graph,
    )

    await mgr.start(w.run)
    state = w.runs.get(w.run)
    assert graph.ainvoke_calls == 1
    assert state.status == RunStatus.CLARIFICATION_REQUIRED
    assert state.clarification.question == "Which fiscal year?"

    await mgr.resume(w.run, command="2026")
    state = w.runs.get(w.run)
    assert graph.ainvoke_calls == 2
    assert state.status == RunStatus.COMPLETED
    assert state.answer.answer == "FY 2026 selected."


def test_dashboard_prompt_and_skills_cleanup(workspace):
    w = workspace
    w.storage.put("dashboard_requests", w.run, {"requested": True})
    seen = []

    class CaptureGraph:
        async def ainvoke(self, agent_input, *, config):
            del config
            seen.append(agent_input)
            return {"structured_response": CoordinatorResponse(answer="Metadata only")}

    mgr = RunManager(
        conversations=w.conversations,
        runs=w.runs,
        results=w.results,
        analyses=w.analyses,
        reports=w.reports,
        agent=CaptureGraph(),
    )
    asyncio.run(mgr.start(w.run))
    dashboard_prompt = " ".join(m["content"] for m in seen[0]["messages"])
    assert "auto_report=True" in dashboard_prompt
    assert "then create_report" not in dashboard_prompt

    report_skill = (ROOT / "skills/reporting/report-design/SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "auto_report=True" in report_skill
    assert not (ROOT / "skills/data-visualization").exists()
    assert not (ROOT / "skills/text-to-sql").exists()

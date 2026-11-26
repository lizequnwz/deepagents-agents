"""Bounded native subagent calls with per-run concurrency isolation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from threading import BoundedSemaphore, Lock
from weakref import WeakKeyDictionary

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command


class DelegationMiddleware(AgentMiddleware):
    """Use the framework's task/checkpoint machinery; limit concurrent assignments per run."""

    def __init__(self, runs, parallel_analyses: int):
        self.runs = runs
        self.parallel_analyses = max(1, int(parallel_analyses))
        self._lock = Lock()
        self._sync_slots: dict[tuple[str, str], BoundedSemaphore] = {}
        self._async_slots: WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Semaphore]
        ] = WeakKeyDictionary()

    @staticmethod
    def _slot_kind(request) -> str | None:
        if request.tool_call["name"] != "task":
            return None
        specialist = request.tool_call["args"].get("subagent_type")
        return "analysis" if specialist == "data-analysis" else "source"

    def _capacity(self, kind: str) -> int:
        return self.parallel_analyses if kind == "analysis" else 1

    def _sync_slot(self, run_id: str, kind: str) -> BoundedSemaphore:
        key = (run_id, kind)
        with self._lock:
            slot = self._sync_slots.get(key)
            if slot is None:
                if len(self._sync_slots) >= 256:
                    idle = [
                        k
                        for k, sem in self._sync_slots.items()
                        if getattr(sem, "_value", 0) >= self._capacity(k[1])
                    ]
                    for k in idle[:128]:
                        self._sync_slots.pop(k, None)
                slot = BoundedSemaphore(self._capacity(kind))
                self._sync_slots[key] = slot
            return slot

    def _async_slot(self, run_id: str, kind: str) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        loop_slots = self._async_slots.get(loop)
        if loop_slots is None:
            loop_slots = {}
            self._async_slots[loop] = loop_slots
        key = (run_id, kind)
        slot = loop_slots.get(key)
        if slot is None:
            if len(loop_slots) >= 256:
                idle_keys = [
                    existing
                    for existing, sem in loop_slots.items()
                    if not sem.locked()
                ]
                for existing in idle_keys[:128]:
                    loop_slots.pop(existing, None)
            slot = asyncio.Semaphore(self._capacity(kind))
            loop_slots[key] = slot
        return slot

    @staticmethod
    def _missing_parallel_plan(request):
        if request.tool_call["name"] != "task" or request.state.get("todos"):
            return None
        message = next(
            (
                m
                for m in reversed(request.state.get("messages", []))
                if isinstance(m, AIMessage)
            ),
            None,
        )
        if message and any(c["name"] == "write_todos" for c in message.tool_calls):
            return None
        assignments = (
            [c for c in message.tool_calls if c["name"] == "task"] if message else []
        )
        if len(assignments) > 1:
            return ToolMessage(
                content="Before dispatching parallel assignments, use write_todos to show a concise analysis plan. Then dispatch these independent assignments together.",
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        return None

    @staticmethod
    def _result(result):
        if isinstance(result, Command) and isinstance(result.update, dict):
            # The coordinator owns these fields. DeepAgents 0.7 SubAgentMiddleware
            # forwards state_schema (not context_schema) to subagents and echoes
            # non-private keys back, which would cause parallel write conflicts.
            result = replace(
                result,
                update={
                    k: v
                    for k, v in result.update.items()
                    if k
                    not in {
                        "thread_id",
                        "run_id",
                        "source_id",
                        "question",
                    }
                },
            )
        return result

    def wrap_tool_call(self, request, handler):
        if reminder := self._missing_parallel_plan(request):
            return reminder
        kind = self._slot_kind(request)
        if kind is None:
            return handler(request)
        run_id = request.state.get("run_id") or "__default__"
        with self._sync_slot(run_id, kind):
            if self.runs is not None:
                if reason := self.runs.analysis_stop_reason(run_id):
                    return ToolMessage(
                        content=reason,
                        tool_call_id=request.tool_call["id"],
                        status="error",
                    )
                if self.runs.cancel_event(run_id).is_set():
                    raise InterruptedError("Run stopped before assignment.")
            return self._result(handler(request))

    async def awrap_tool_call(self, request, handler):
        if reminder := self._missing_parallel_plan(request):
            return reminder
        kind = self._slot_kind(request)
        if kind is None:
            return await handler(request)
        run_id = request.state.get("run_id") or "__default__"
        async with self._async_slot(run_id, kind):
            if self.runs is not None:
                if reason := self.runs.analysis_stop_reason(run_id):
                    return ToolMessage(
                        content=reason,
                        tool_call_id=request.tool_call["id"],
                        status="error",
                    )
                if self.runs.cancel_event(run_id).is_set():
                    raise InterruptedError("Run stopped before assignment.")
            return self._result(await handler(request))

"""Exercise the metadata-only dashboard preview through the real API."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, RLock
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage

from data_analytics_agent.agents.data_analysis import tools as analysis_tools
from data_analytics_agent.agents.text_to_sql import tools as sql_tools
from data_analytics_agent.api import create_app
from data_analytics_agent.dashboard import layout
from data_analytics_agent.dashboard.service import DashboardService
from data_analytics_agent.schemas import SavedResult
from tests.test_dashboard_api import services_for
from tests.test_dashboards import dashboard as dashboard  # noqa: PLC0414


@pytest.fixture
def preview_api(dashboard, test_settings, monkeypatch):
    w = dashboard
    services = services_for(w, test_settings)
    invoke = AsyncMock()
    model = Mock()
    model.with_structured_output.return_value.ainvoke = invoke
    factory = Mock(return_value=model)
    monkeypatch.setattr(layout, "_build_chat_model", factory)
    endpoint = f"/api/conversations/{w.thread}/dashboards/{w.revision.dashboard_id}"
    request = {
        "expected_revision": w.revision.revision_id,
        "instruction": "Lead with the supporting table.",
    }
    invoke.return_value = {
        "components": [
            {"component_id": "detail", "span": 3},
            {"component_id": "sales", "span": 1},
            {"component_id": "trend", "span": 2},
        ]
    }
    return services, factory, model, invoke, endpoint, request


def test_preview_generates_and_compiles_metadata_only_without_side_effects(
    dashboard, preview_api, monkeypatch
):
    w = dashboard
    services, factory, model, invoke, endpoint, request = preview_api

    def forbidden(*args, **kwargs):
        pytest.fail("A layout preview must only read saved dashboard metadata.")

    with TestClient(create_app(services)) as client:
        saved_revision = client.get(endpoint).json()["revision"]
        saved_history = client.get(f"{endpoint}/revisions").json()
        saved_conversation = client.get(f"/api/conversations/{w.thread}").json()
        with monkeypatch.context() as guard:
            guard.setattr(services, "agent_for_source", forbidden)
            guard.setattr(services, "backend_for_source", forbidden)
            guard.setattr(services, "manager", forbidden)
            guard.setattr(sql_tools, "execute_query", forbidden)
            guard.setattr(analysis_tools, "execute_python", forbidden)
            guard.setattr(DashboardService, "view", forbidden)
            guard.setattr(SavedResult, "read_rows", forbidden)
            guard.setattr(services.results, "get", forbidden)
            guard.setattr(services.results, "save_batches", forbidden)
            guard.setattr(services.reports, "save", forbidden)
            guard.setattr(services.runs, "create", forbidden)
            guard.setattr(services.storage, "put", forbidden)
            guard.setattr(services.storage, "commit", forbidden)
            response = client.post(f"{endpoint}/surface", json=request)
        assert response.status_code == 200, response.text
        assert client.get(endpoint).json()["revision"] == saved_revision
        assert client.get(f"{endpoint}/revisions").json() == saved_history
        assert client.get(f"/api/conversations/{w.thread}").json() == saved_conversation

    factory.assert_called_once_with(services.settings)
    model.with_structured_output.assert_called_once()
    assert model.with_structured_output.call_args.kwargs == {
        "method": "function_calling"
    }
    invoke.assert_awaited_once()
    system, payload = invoke.await_args.args[0]
    assert isinstance(system, SystemMessage)
    assert isinstance(payload, HumanMessage)
    assert json.loads(payload.content) == {
        "instruction": request["instruction"],
        "components": [
            {"component_id": "sales", "label": "Sales", "span": 1, "type": "metric"},
            {
                "component_id": "trend",
                "label": "Sales by region",
                "span": 2,
                "type": "chart",
            },
            {
                "component_id": "detail",
                "label": "Supporting data",
                "span": 3,
                "type": "table",
            },
        ],
    }
    body = response.json()
    assert body["dashboard_id"] == w.revision.dashboard_id
    assert body["revision_id"] == w.revision.revision_id
    (message,) = body["messages"]
    assert message["version"] == "1.0"
    surface = message["createSurface"]
    assert surface["sendDataModel"] is False
    assert "dataModel" not in surface
    root, *leaves = surface["components"]
    assert root["id"] == "root" and root["component"] == "DashboardGrid"
    assert root["children"] == [leaf["id"] for leaf in leaves]
    assert [
        (leaf["component"], leaf["componentId"], leaf["span"]) for leaf in leaves
    ] == [
        ("TableRef", "detail", 3),
        ("MetricRef", "sales", 1),
        ("ChartRef", "trend", 2),
    ]
    assert all(
        leaf.keys().isdisjoint({"value", "formatted_value", "rows", "figure"})
        for leaf in leaves
    )


def test_preview_checks_scope_revision_and_input_before_model(preview_api):
    services, factory, _, _, endpoint, request = preview_api
    other_threads = [
        services.conversations.create(source) for source in ("test", "test_alt")
    ]
    dashboard_id = endpoint.rsplit("/", 1)[1]
    with TestClient(create_app(services)) as client:
        assert client.get(f"{endpoint}/surface").status_code == 405
        for other_thread in other_threads:
            assert (
                client.post(
                    f"/api/conversations/{other_thread}/dashboards/{dashboard_id}/surface",
                    json=request,
                ).status_code
                == 404
            )
        assert (
            client.post(
                f"{endpoint}/surface", json={**request, "expected_revision": "stale"}
            ).status_code
            == 409
        )
        for invalid in (
            {"instruction": " "},
            {"instruction": "x" * 501},
            {"sql": "SELECT 1"},
        ):
            assert (
                client.post(
                    f"{endpoint}/surface", json={**request, **invalid}
                ).status_code
                == 422
            )
    factory.assert_not_called()


def test_preview_rejects_invalid_model_results_and_reports_model_unavailability(
    preview_api, monkeypatch
):
    services, _, _, invoke, endpoint, request = preview_api
    original = invoke.return_value["components"]
    malformed = (
        {"components": original[1:]},
        {"components": [original[0], original[0], original[2]]},
        {"components": [{**original[0], "component_id": "foreign"}, *original[1:]]},
        {"components": [{**original[0], "span": 4}, *original[1:]]},
        {"components": [{**original[0], "value": 999}, *original[1:]]},
    )
    with TestClient(create_app(services)) as client:
        for result in malformed:
            invoke.return_value = result
            response = client.post(f"{endpoint}/surface", json=request)
            assert response.status_code == 502, response.text
        invoke.side_effect = RuntimeError("Private upstream detail")
        unavailable = client.post(f"{endpoint}/surface", json=request)
        assert unavailable.status_code == 503
        assert "Private upstream detail" not in unavailable.text

        async def stall(_messages):
            await asyncio.Event().wait()

        monkeypatch.setattr(layout, "_LAYOUT_TIMEOUT_SECONDS", 0.01)
        invoke.side_effect = stall
        assert client.post(f"{endpoint}/surface", json=request).status_code == 503
        assert (
            client.get(endpoint).json()["revision"]["revision_id"]
            == request["expected_revision"]
        )


def test_preview_rejects_revision_superseded_during_generation(preview_api):
    services, _, _, invoke, endpoint, request = preview_api
    started, release = Event(), Event()

    async def generate(_messages):
        started.set()
        assert await asyncio.to_thread(release.wait, 5)
        return invoke.return_value

    invoke.side_effect = generate
    with TestClient(create_app(services)) as client, ThreadPoolExecutor(2) as executor:
        pending = executor.submit(client.post, f"{endpoint}/surface", json=request)
        try:
            assert started.wait(timeout=5)
            latest = executor.submit(
                client.post,
                f"{endpoint}/view",
                json={
                    "expected_revision": request["expected_revision"],
                    "request_id": "new-head",
                    "title": "A new saved revision",
                },
            ).result(timeout=5)
            assert latest.status_code == 200, latest.text
        finally:
            release.set()
        response = pending.result(timeout=5)
        assert response.status_code == 409, response.text
        assert client.get(endpoint).json()["revision"] == latest.json()["revision"]


@pytest.mark.parametrize("phase", ["admission", "completion"])
def test_contended_preview_lock_leaves_other_requests_responsive(
    dashboard, preview_api, monkeypatch, phase
):
    services, _, _, invoke, endpoint, request = preview_api
    lock = RLock()
    waiting = Event()
    model_started, release_model = Event(), Event()

    class ObservableLock:
        def __enter__(self):
            waiting.set()
            return lock.__enter__()

        def __exit__(self, *exc_info):
            return lock.__exit__(*exc_info)

    async def generate(_messages):
        model_started.set()
        assert await asyncio.to_thread(release_model.wait, 5)
        return invoke.return_value

    monkeypatch.setattr(services, "_lock", ObservableLock())
    invoke.side_effect = generate

    with TestClient(create_app(services)) as client, ThreadPoolExecutor(2) as executor:
        if phase == "completion":
            pending = executor.submit(client.post, f"{endpoint}/surface", json=request)
            assert model_started.wait(5)
        else:
            release_model.set()

        with lock:
            waiting.clear()
            if phase == "admission":
                pending = executor.submit(
                    client.post, f"{endpoint}/surface", json=request
                )
            else:
                release_model.set()
            assert waiting.wait(5)
            probe = executor.submit(
                client.get, f"/api/conversations/{dashboard.thread}"
            )
            assert probe.result(timeout=2).status_code == 200

        response = pending.result(timeout=5)
        assert response.status_code == 200, response.text


def test_blocked_model_setup_has_deadline_and_keeps_api_responsive(
    dashboard, preview_api, monkeypatch
):
    services, factory, model, invoke, endpoint, request = preview_api
    factory_started, release_factory = Event(), Event()

    def slow_factory(_settings):
        factory_started.set()
        assert release_factory.wait(5)
        return model

    factory.side_effect = slow_factory
    monkeypatch.setattr(layout, "_LAYOUT_TIMEOUT_SECONDS", 0.25)

    with TestClient(create_app(services)) as client, ThreadPoolExecutor(2) as executor:
        pending = executor.submit(client.post, f"{endpoint}/surface", json=request)
        try:
            assert factory_started.wait(5)
            probe = executor.submit(
                client.get, f"/api/conversations/{dashboard.thread}"
            )
            assert probe.result(timeout=2).status_code == 200
            assert pending.result(timeout=2).status_code == 503
        finally:
            release_factory.set()

    invoke.assert_not_awaited()

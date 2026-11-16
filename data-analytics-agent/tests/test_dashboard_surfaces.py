"""A2UI layouts reference the canonical widgets of one saved revision."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from referencing import Registry, Resource

from data_analytics_agent.dashboard.schemas import (
    ChartComponent,
    DashboardRevision,
    DashboardSpec,
    TextComponent,
)
from data_analytics_agent.dashboard.surfaces import (
    ANALYTICAL_CATALOG_ID,
    AnalyticalSurface,
    LayoutItem,
    SurfaceLayout,
    compile_dashboard_surface,
)


@pytest.fixture
def revision():
    return DashboardRevision.model_validate(
        {
            "dashboard_id": "sales-dashboard",
            "revision_id": "sales-revision",
            "version": 1,
            "thread_id": "sales-thread",
            "source_id": "sales-source",
            "run_id": "sales-run",
            "report_id": "sales-report",
            "question": "Analyze sales",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "spec": {
                "title": "Sales dashboard",
                "components": [
                    {
                        "id": "total-sales",
                        "type": "metric",
                        "metric": {
                            "label": "Total sales",
                            "result_id": "private-result",
                            "column": "sales",
                        },
                    },
                    {"id": "trend", "type": "chart", "chart_id": "private-line"},
                    {
                        "id": "rank",
                        "type": "chart",
                        "chart_id": "private-bar",
                        "span": 3,
                    },
                    {"id": "detail", "type": "table", "result_id": "private-result"},
                    {"id": "scope", "type": "text", "body": "Private narrative"},
                ],
            },
        }
    )


def test_default_surface_compiles_exactly_one_reference_only_a2ui_message(revision):
    surface = compile_dashboard_surface(revision)
    payload = surface.model_dump(mode="json")
    assert payload == {
        "dashboard_id": "sales-dashboard",
        "revision_id": "sales-revision",
        "messages": [
            {
                "version": "1.0",
                "createSurface": {
                    "surfaceId": "dashboard-sales-revision",
                    "catalogId": ANALYTICAL_CATALOG_ID,
                    "sendDataModel": False,
                    "components": [
                        {
                            "id": "root",
                            "component": "DashboardGrid",
                            "children": [f"widget_{i}" for i in range(5)],
                        },
                        {
                            "id": "widget_0",
                            "component": "MetricRef",
                            "componentId": "total-sales",
                            "span": 1,
                        },
                        {
                            "id": "widget_1",
                            "component": "ChartRef",
                            "componentId": "trend",
                            "span": 2,
                        },
                        {
                            "id": "widget_2",
                            "component": "ChartRef",
                            "componentId": "rank",
                            "span": 3,
                        },
                        {
                            "id": "widget_3",
                            "component": "TableRef",
                            "componentId": "detail",
                            "span": 3,
                        },
                        {
                            "id": "widget_4",
                            "component": "NoteRef",
                            "componentId": "scope",
                            "span": 3,
                        },
                    ],
                },
            }
        ],
    }
    assert compile_dashboard_surface(revision) == surface
    assert AnalyticalSurface.model_validate(payload) == surface


def test_generated_surface_orders_existing_widgets_and_applies_only_spans(revision):
    saved_spec = revision.spec.model_dump()
    layout = SurfaceLayout.model_validate(
        {
            "components": [
                {"component_id": "rank", "span": 2},
                {"component_id": "total-sales", "span": 3},
                {"component_id": "scope", "span": 1},
                {"component_id": "trend", "span": 2},
                {"component_id": "detail", "span": 3},
            ]
        }
    )
    root, *widgets = (
        compile_dashboard_surface(revision, layout).messages[0].createSurface.components
    )
    assert root.children == ["widget_2", "widget_0", "widget_4", "widget_1", "widget_3"]
    assert [widget.componentId for widget in widgets] == [
        item.component_id for item in layout.components
    ]
    assert [widget.span for widget in widgets] == [2, 3, 1, 2, 3]
    assert revision.spec.model_dump() == saved_spec


@pytest.mark.parametrize("change", ["missing", "duplicate", "unknown", "extra"])
def test_layout_must_be_an_exact_permutation(revision, change):
    items = [
        {"component_id": item.id, "span": item.span}
        for item in revision.spec.components
    ]
    if change == "missing":
        items.pop()
    elif change == "duplicate":
        items[-1] = items[0]
    elif change == "unknown":
        items[-1] = {"component_id": "foreign", "span": 1}
    else:
        items.append({"component_id": "foreign", "span": 1})
    layout = SurfaceLayout.model_validate({"components": items})
    with pytest.raises(ValueError, match="each saved dashboard component exactly once"):
        compile_dashboard_surface(revision, layout)


@pytest.mark.parametrize("span", [0, 4, "1", 1.0, True])
def test_layout_spans_are_strict_integers(span):
    with pytest.raises(ValidationError):
        SurfaceLayout.model_validate(
            {"components": [{"component_id": "trend", "span": span}]}
        )


@pytest.mark.parametrize("field", ["value", "result_id", "chart_id", "action", "url"])
def test_layout_rejects_fields_that_change_widget_meaning(field):
    with pytest.raises(ValidationError):
        SurfaceLayout.model_validate(
            {"components": [{"component_id": "trend", "span": 2, field: "unexpected"}]}
        )


def test_layout_enforces_exact_ids_and_component_limits():
    item = {"component_id": "trend", "span": 2}
    for components in ([], [item] * 61, [{**item, "component_id": " trend "}]):
        with pytest.raises(ValidationError):
            SurfaceLayout.model_validate({"components": components})


def test_wire_rejects_inline_data_and_unregistered_components(revision):
    payload = compile_dashboard_surface(revision).model_dump(mode="json")
    message = payload["messages"][0]
    message["createSurface"]["dataModel"] = {"value": 999}
    with pytest.raises(ValidationError):
        AnalyticalSurface.model_validate(payload)
    del message["createSurface"]["dataModel"]
    message["createSurface"]["components"][1]["component"] = "HTML"
    with pytest.raises(ValidationError):
        AnalyticalSurface.model_validate(payload)


def test_empty_chart_keeps_same_widget_reference(revision):
    original = compile_dashboard_surface(revision)
    spec = revision.spec.model_copy(deep=True)
    spec.components[1] = ChartComponent(id="trend", empty_result_id="empty")
    assert (
        compile_dashboard_surface(revision.model_copy(update={"spec": spec}))
        == original
    )


@pytest.fixture
def catalog():
    catalog_path = (
        Path(__file__).parents[1] / "data_analytics_agent/dashboard/a2ui_catalog.json"
    )
    return json.loads(catalog_path.read_text(encoding="utf-8"))


def test_compiler_components_match_a2ui_catalog(revision, catalog):
    message = compile_dashboard_surface(revision).model_dump(mode="json")["messages"][0]
    assert catalog["protocolVersion"] == message["version"]
    assert catalog["catalogId"] == message["createSurface"]["catalogId"]
    validator = Draft202012Validator({**catalog, "$ref": "#/$defs/anyComponent"})
    grid, *widgets = message["createSurface"]["components"]
    for component in (grid, *widgets):
        validator.validate(component)
    assert catalog["components"][grid["component"]]["allowedParents"] == ["Surface"]
    assert set(catalog["components"][grid["component"]]["allowedChildren"]) == {
        widget["component"] for widget in widgets
    }
    assert all(
        catalog["components"][widget["component"]]["allowedParents"]
        == ["DashboardGrid"]
        for widget in widgets
    )


@pytest.fixture
def wire_validator(catalog):
    schema_path = Path(__file__).parent / "fixtures/a2ui/create_surface_v1.json"
    wire_schema = json.loads(schema_path.read_text(encoding="utf-8"))
    registry = Registry().with_resource(
        "https://a2ui.org/specification/v1_0/catalog.json",
        Resource.from_contents(catalog),
    )
    return Draft202012Validator(wire_schema, registry=registry)


def test_message_matches_the_official_a2ui_v1_create_surface_schema(
    revision, wire_validator
):
    [message] = compile_dashboard_surface(revision).model_dump(mode="json")["messages"]
    wire_validator.validate(message)

    assert not wire_validator.is_valid({**message, "version": "v1.0"})
    assert not wire_validator.is_valid(
        {
            **message,
            "createSurface": {**message["createSurface"], "theme": {}},
        }
    )


@pytest.mark.parametrize("widget_count", [1, 60])
def test_surface_remains_conformant_at_widget_count_boundaries(
    revision, wire_validator, widget_count
):
    spec = DashboardSpec(
        title=revision.spec.title,
        components=[
            TextComponent(id=f"{index}-note", body="Saved scope note")
            for index in range(widget_count)
        ],
    )
    layout = SurfaceLayout(
        components=[
            LayoutItem(component_id=component.id, span=1 + index % 3)
            for index, component in enumerate(reversed(spec.components))
        ],
    )
    [message] = compile_dashboard_surface(
        revision.model_copy(update={"spec": spec}), layout
    ).model_dump(mode="json")["messages"]

    wire_validator.validate(message)
    root, *widgets = message["createSurface"]["components"]
    order = range(widget_count - 1, -1, -1)
    assert root["children"] == [f"widget_{index}" for index in order]
    assert [widget["id"] for widget in widgets] == root["children"]
    assert [widget["componentId"] for widget in widgets] == [
        f"{index}-note" for index in order
    ]

"""Compile a saved dashboard layout into the app's read-only A2UI catalog."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from data_analytics_agent.dashboard.schemas import (
    DashboardModel,
    DashboardRevision,
    Identifier,
)

ANALYTICAL_CATALOG_ID = "analytics-workspace:dashboard-layout-v1"
A2UI_VERSION = "1.0"

Span = Annotated[int, Field(strict=True, ge=1, le=3)]
WidgetId = Annotated[str, Field(pattern=r"^widget_[0-9]+$")]
WidgetType = Literal["MetricRef", "ChartRef", "TableRef", "NoteRef"]
WIDGET_TYPES: dict[str, WidgetType] = {
    "metric": "MetricRef",
    "chart": "ChartRef",
    "table": "TableRef",
    "text": "NoteRef",
}


class LayoutItem(DashboardModel):
    model_config = ConfigDict(str_strip_whitespace=False)

    component_id: Identifier
    span: Span


class SurfaceLayout(DashboardModel):
    """The model can order and size the existing widgets of a saved revision."""

    components: list[LayoutItem] = Field(min_length=1, max_length=60)


class DashboardGrid(DashboardModel):
    id: Literal["root"] = "root"
    component: Literal["DashboardGrid"] = "DashboardGrid"
    children: list[WidgetId] = Field(min_length=1, max_length=60)


class WidgetReference(DashboardModel):
    id: WidgetId
    component: WidgetType
    componentId: Identifier
    span: Span


SurfaceComponent = Annotated[
    DashboardGrid | WidgetReference, Field(discriminator="component")
]


class CreateSurface(DashboardModel):
    surfaceId: str = Field(min_length=1)
    catalogId: Literal[ANALYTICAL_CATALOG_ID] = ANALYTICAL_CATALOG_ID
    components: list[SurfaceComponent] = Field(min_length=2, max_length=61)
    sendDataModel: Literal[False] = False


class CreateSurfaceMessage(DashboardModel):
    version: Literal[A2UI_VERSION] = A2UI_VERSION
    createSurface: CreateSurface


class AnalyticalSurface(DashboardModel):
    dashboard_id: str
    revision_id: str
    messages: tuple[CreateSurfaceMessage]


def compile_dashboard_surface(
    revision: DashboardRevision, layout: SurfaceLayout | None = None
) -> AnalyticalSurface:
    """Compile trusted widget references from a committed revision's specification."""
    widgets = {component.id: component for component in revision.spec.components}
    wire_ids = {
        component_id: f"widget_{index}" for index, component_id in enumerate(widgets)
    }
    if layout is None:
        layout = SurfaceLayout(
            components=[
                LayoutItem(component_id=widget.id, span=widget.span)
                for widget in widgets.values()
            ]
        )
    if (
        len(layout.components) != len(widgets)
        or {item.component_id for item in layout.components} != widgets.keys()
    ):
        raise ValueError(
            "Surface layout must include each saved dashboard component exactly once."
        )

    references = [
        WidgetReference(
            id=wire_ids[item.component_id],
            component=WIDGET_TYPES[widgets[item.component_id].type],
            componentId=item.component_id,
            span=item.span,
        )
        for item in layout.components
    ]
    root = DashboardGrid(children=[widget.id for widget in references])
    return AnalyticalSurface(
        dashboard_id=revision.dashboard_id,
        revision_id=revision.revision_id,
        messages=(
            CreateSurfaceMessage(
                createSurface=CreateSurface(
                    surfaceId=f"dashboard-{revision.revision_id}",
                    components=[root, *references],
                )
            ),
        ),
    )

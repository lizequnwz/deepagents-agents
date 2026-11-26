"""Native Streamlit dynamic dashboard canvas over the shared dashboard service."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import uuid4

import plotly.graph_objects as go
import streamlit as st

from data_analytics_agent.ui.api_client import APIError

_METRIC_FORMAT_PRESETS: dict[str, str] = {
    "Standard decimal (1,234.56)": ",.2f",
    "Whole number (1,235)": ",.0f",
    "One decimal (1,234.6)": ",.1f",
    "Percent (12.3%)": ".1%",
    "Signed decimal (+1,234.56)": "+,.2f",
}


def _sync_metric_format_preset(preset_key: str, input_key: str) -> None:
    chosen = st.session_state.get(preset_key)
    if chosen in _METRIC_FORMAT_PRESETS:
        st.session_state[input_key] = _METRIC_FORMAT_PRESETS[chosen]


def _parse_iso_date(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        except ValueError:
            return None


def pack_dashboard_rows(
    components: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group components into horizontal KPI strips and span-aware 3-column grid rows."""
    rows: list[tuple[str, list[dict[str, Any]]]] = []
    index = 0
    total = len(components)
    while index < total:
        component = components[index]
        span = max(1, min(3, int(component.get("span") or 1)))
        if component.get("type") == "metric" and span == 1:
            strip = [component]
            index += 1
            while (
                index < total
                and len(strip) < 4
                and components[index].get("type") == "metric"
                and max(1, min(3, int(components[index].get("span") or 1))) == 1
            ):
                strip.append(components[index])
                index += 1
            rows.append(("metrics", strip))
            continue

        grid_row = [component]
        used = span
        index += 1
        while index < total and used < 3:
            nxt = components[index]
            nxt_span = max(1, min(3, int(nxt.get("span") or 1)))
            if nxt.get("type") == "metric" and nxt_span == 1:
                break
            if used + nxt_span > 3:
                break
            grid_row.append(nxt)
            used += nxt_span
            index += 1
        rows.append(("grid", grid_row))
    return rows


def extract_plotly_selection_values(selection_event: Any, point_key: str) -> list[Any]:
    """Extract unique clicked values from a Streamlit Plotly selection event."""
    if not selection_event:
        return []
    selection = (
        selection_event.get("selection")
        if isinstance(selection_event, dict)
        else getattr(selection_event, "selection", None)
    )
    if not selection:
        return []
    points = (
        selection.get("points")
        if isinstance(selection, dict)
        else getattr(selection, "points", None)
    ) or []
    values: list[Any] = []
    seen: set[str] = set()
    for point in points:
        if not isinstance(point, dict):
            continue
        raw = point.get(point_key)
        if raw is None and point_key == "label":
            raw = point.get("x")
        if raw is None:
            continue
        marker = repr(raw)
        if marker not in seen:
            seen.add(marker)
            values.append(raw)
    return values[:100]


def _dashboard_definition_map(revision: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        item["id"]: item
        for item in (revision.get("spec") or {}).get("components") or []
    }


def _render_metric_card(
    client,
    prefix: str,
    selected: str,
    revision: dict[str, Any],
    component: dict[str, Any],
    definition: dict[str, Any] | None,
    *,
    controls_disabled: bool,
) -> None:
    identity = revision["revision_id"]
    comp_id = component["id"]
    st.metric(
        label=component["title"],
        value=component.get("formatted_value") or "—",
        help=component.get("body") or None,
        border=True,
    )
    for warning in component.get("warnings") or []:
        st.caption(warning)
    if definition and definition.get("type") == "metric":
        current_fmt = (definition.get("metric") or {}).get("number_format", ",.2f")
        with st.popover(
            "Format",
            icon=":material/tune:",
            help="Adjust display number format without rerunning queries",
        ):
            preset_key = f"metric_fmt_preset_{identity}_{comp_id}"
            input_key = f"metric_fmt_input_{identity}_{comp_id}"
            preset_values = list(_METRIC_FORMAT_PRESETS.values())
            if current_fmt in preset_values:
                preset_labels = list(_METRIC_FORMAT_PRESETS)
                default_idx = preset_values.index(current_fmt)
            else:
                preset_labels = [f"Custom ({current_fmt})", *_METRIC_FORMAT_PRESETS]
                default_idx = 0
            st.session_state.setdefault(input_key, current_fmt)
            st.selectbox(
                "Preset",
                preset_labels,
                index=default_idx,
                key=preset_key,
                disabled=controls_disabled,
                on_change=_sync_metric_format_preset,
                args=(preset_key, input_key),
            )
            custom_fmt = st.text_input(
                "Python format",
                key=input_key,
                disabled=controls_disabled,
            )
            if st.button(
                "Apply format",
                key=f"metric_fmt_save_{identity}_{comp_id}",
                type="primary",
                disabled=controls_disabled or not custom_fmt.strip(),
            ):
                try:
                    client.request(
                        "POST",
                        f"{prefix}/{selected}/presentation",
                        json={
                            "expected_revision": identity,
                            "request_id": str(uuid4()),
                            "metric_formats": {comp_id: custom_fmt.strip()},
                        },
                    )
                except APIError as exc:
                    st.error(str(exc))
                else:
                    st.rerun()


def _render_component_card(
    client,
    prefix: str,
    selected: str,
    revision: dict[str, Any],
    view: dict[str, Any],
    component: dict[str, Any],
    definition: dict[str, Any] | None,
    *,
    controls_disabled: bool,
    editing: bool,
    order_state_key: str,
    spans_state_key: str,
) -> None:
    identity = revision["revision_id"]
    comp_id = component["id"]
    comp_type = component["type"]

    with st.container(border=True):
        if editing:
            order: list[str] = list(st.session_state[order_state_key])
            spans: dict[str, int] = dict(st.session_state[spans_state_key])
            pos = order.index(comp_id) if comp_id in order else 0
            with st.container(horizontal=True, vertical_alignment="center"):
                st.caption(f"**{component['title']}** · `{comp_id}`")
                if st.button(
                    "↑",
                    key=f"move_up_{identity}_{comp_id}",
                    disabled=controls_disabled or pos == 0,
                    help="Move panel earlier",
                ):
                    order[pos - 1], order[pos] = order[pos], order[pos - 1]
                    st.session_state[order_state_key] = order
                    st.rerun()
                if st.button(
                    "↓",
                    key=f"move_down_{identity}_{comp_id}",
                    disabled=controls_disabled or pos >= len(order) - 1,
                    help="Move panel later",
                ):
                    order[pos + 1], order[pos] = order[pos], order[pos + 1]
                    st.session_state[order_state_key] = order
                    st.rerun()
                chosen_span = st.segmented_control(
                    "Width",
                    options=[1, 2, 3],
                    default=spans.get(comp_id, component.get("span", 1)),
                    format_func=lambda w: f"{w}/3",
                    key=f"span_ctrl_{identity}_{comp_id}",
                    label_visibility="collapsed",
                    disabled=controls_disabled,
                )
                if chosen_span and chosen_span != spans.get(comp_id):
                    spans[comp_id] = int(chosen_span)
                    st.session_state[spans_state_key] = spans
                    st.rerun()

        if comp_type == "metric":
            _render_metric_card(
                client,
                prefix,
                selected,
                revision,
                component,
                definition,
                controls_disabled=controls_disabled,
            )
            return

        header_cols = st.columns([4, 1], vertical_alignment="center")
        header_cols[0].markdown(f"**{component['title']}**")
        if comp_type in {"chart", "table"}:
            with header_cols[1]:
                with st.popover(
                    "Investigate",
                    icon=":material/search:",
                    help="Ask a scoped follow-up on this panel",
                ):
                    with st.form(f"drill_form_{identity}_{comp_id}"):
                        q = st.text_input(
                            "Question",
                            placeholder="Explain drivers or compare segments...",
                            key=f"drill_q_{identity}_{comp_id}",
                            disabled=controls_disabled,
                        )
                        if (
                            st.form_submit_button(
                                "Run investigation",
                                type="primary",
                                disabled=controls_disabled,
                            )
                            and q.strip()
                        ):
                            try:
                                client.request(
                                    "POST",
                                    f"{prefix}/{selected}/actions",
                                    json={
                                        "expected_revision": identity,
                                        "request_id": str(uuid4()),
                                        "action": "drill",
                                        "component_id": comp_id,
                                        "question": q.strip(),
                                    },
                                )
                            except APIError as exc:
                                st.error(str(exc))
                            else:
                                st.rerun()

        if comp_type == "chart":
            if component.get("figure"):
                selection_fields = component.get("selection_fields") or []
                selection_event = st.plotly_chart(
                    go.Figure(component["figure"]),
                    width="stretch",
                    key=f"dashboard_chart_{identity}_{comp_id}",
                    on_select="rerun" if selection_fields else "ignore",
                    selection_mode=("points",),
                    config={"displaylogo": False, "responsive": True},
                )
                if selection_fields and selection_event:
                    if len(selection_fields) > 1:
                        field_idx = st.selectbox(
                            "Selection dimension",
                            range(len(selection_fields)),
                            format_func=lambda idx: selection_fields[idx]["label"],
                            key=f"xsel_dim_{identity}_{comp_id}",
                            label_visibility="collapsed",
                        )
                        field_info = selection_fields[field_idx]
                    else:
                        field_info = selection_fields[0]
                    picked = extract_plotly_selection_values(
                        selection_event, field_info["point_key"]
                    )
                    if picked:
                        preview = ", ".join(str(v) for v in picked[:4])
                        if len(picked) > 4:
                            preview += f" (+{len(picked) - 4} more)"
                        st.caption(
                            f"Selected **{field_info['label']}**: {preview}"
                        )
                        matching_filter = next(
                            (
                                f
                                for f in view.get("filters") or []
                                if f.get("kind") == "category"
                                and any(
                                    b["component_id"] == comp_id
                                    and b["column"] == field_info["column"]
                                    for b in f.get("bindings") or []
                                )
                            ),
                            None,
                        )
                        with st.container(horizontal=True):
                            if matching_filter and st.button(
                                f"Filter by {field_info['label']}",
                                key=f"xfilter_{identity}_{comp_id}",
                                type="primary",
                                disabled=controls_disabled,
                            ):
                                next_values = dict(
                                    revision.get("applied_filters") or {}
                                )
                                next_values[matching_filter["id"]] = picked
                                try:
                                    client.request(
                                        "POST",
                                        f"{prefix}/{selected}/actions",
                                        json={
                                            "expected_revision": identity,
                                            "request_id": str(uuid4()),
                                            "action": "filter",
                                            "filter_values": next_values,
                                        },
                                    )
                                except APIError as exc:
                                    st.error(str(exc))
                                else:
                                    st.rerun()
                            if component.get("analysis_result_id") and st.button(
                                "Explain selection",
                                key=f"xdrill_{identity}_{comp_id}",
                                disabled=controls_disabled,
                            ):
                                try:
                                    client.request(
                                        "POST",
                                        f"{prefix}/{selected}/actions",
                                        json={
                                            "expected_revision": identity,
                                            "request_id": str(uuid4()),
                                            "action": "drill",
                                            "component_id": comp_id,
                                            "selection": {
                                                "result_id": component["analysis_result_id"],
                                                "column": field_info["column"],
                                                "values": picked,
                                            },
                                            "question": f"Explain the selected {field_info['column']} observations within the applied dashboard scope.",
                                        },
                                    )
                                except APIError as exc:
                                    st.error(str(exc))
                                else:
                                    st.rerun()
            else:
                st.info("No data matches the applied filters.")
            if component.get("analysis_result_id"):
                st.link_button(
                    "CSV",
                    client.dataset_download_url(component["analysis_result_id"], "csv"),
                    icon=":material/download:",
                )
        elif comp_type == "table":
            rows = component.get("rows") or []
            if rows:
                st.dataframe(
                    rows,
                    column_order=component.get("columns") or None,
                    hide_index=True,
                    width="stretch",
                )
            else:
                st.info("No rows match the applied filters.")
            row_count = component.get("row_count")
            if row_count is not None:
                st.caption(f"Showing {len(rows):,} of {row_count:,} saved rows.")
            if component.get("result_id"):
                with st.container(horizontal=True):
                    st.link_button(
                        "CSV",
                        client.dataset_download_url(component["result_id"], "csv"),
                        icon=":material/download:",
                    )
                    st.link_button(
                        "Parquet",
                        client.dataset_download_url(component["result_id"], "parquet"),
                        icon=":material/download:",
                    )
        elif component.get("body"):
            st.markdown(component["body"])

        for warning in component.get("warnings") or []:
            st.caption(warning)
        for note in component.get("notes") or []:
            st.caption(note)


def _render_add_filter_popover(
    client,
    prefix: str,
    selected: str,
    revision: dict[str, Any],
    view: dict[str, Any],
    *,
    controls_disabled: bool,
) -> None:
    identity = revision["revision_id"]
    data_components = [
        comp
        for comp in view.get("components") or []
        if comp.get("type") in {"metric", "chart", "table"}
        and (comp.get("analysis_result_id") or comp.get("result_id"))
    ]
    if not data_components:
        return
    # Collect known columns from table/chart components so users can pick instead of guessing.
    candidate_columns: list[str] = []
    for comp in data_components:
        for col in comp.get("columns") or []:
            if col not in candidate_columns:
                candidate_columns.append(col)
        for sf in comp.get("selection_fields") or []:
            col = sf.get("column")
            if col and col not in candidate_columns:
                candidate_columns.append(col)
    default_bound = [
        c["id"] for c in data_components if c.get("type") in {"chart", "table"}
    ] or [c["id"] for c in data_components]
    with st.popover(
        "Add filter",
        icon=":material/filter_alt:",
        disabled=controls_disabled,
    ):
        with st.form(f"add_filter_form_{identity}"):
            label = st.text_input(
                "Filter label",
                placeholder="e.g. Region or Date",
                key=f"add_filter_label_{identity}",
            )
            kind = st.selectbox(
                "Filter kind",
                ["category", "date_range"],
                key=f"add_filter_kind_{identity}",
            )
            if candidate_columns:
                column = st.selectbox(
                    "Column name",
                    options=candidate_columns,
                    accept_new_options=True,
                    key=f"add_filter_col_select_{identity}",
                    help="Select or type an exact column present in every bound panel's dataset.",
                )
            else:
                column = st.text_input(
                    "Column name",
                    placeholder="Exact saved column name",
                    key=f"add_filter_col_text_{identity}",
                    help="Must exist in every bound component's saved dataset.",
                )
            chosen_ids = st.multiselect(
                "Bound panels",
                options=[c["id"] for c in data_components],
                default=default_bound,
                key=f"add_filter_panels_{identity}",
                format_func=lambda cid: next(
                    (c["title"] for c in data_components if c["id"] == cid), cid
                ),
            )
            submit = st.form_submit_button("Save filter", type="primary")
        if submit:
            clean_id = (
                "".join(
                    ch.lower() if ch.isalnum() else "_" for ch in label.strip()
                ).strip("_")
                or f"filter_{len(view.get('filters') or []) + 1}"
            )
            if not label.strip() or not column.strip() or not chosen_ids:
                st.error("Provide a label, exact column name, and at least one panel.")
                return
            existing_filters = list((revision.get("spec") or {}).get("filters") or [])
            existing_filters.append(
                {
                    "id": clean_id,
                    "label": label.strip(),
                    "kind": kind,
                    "description": "",
                    "bindings": [
                        {"component_id": cid, "column": column.strip()}
                        for cid in chosen_ids
                    ],
                    "default_values": [],
                }
            )
            try:
                client.request(
                    "POST",
                    f"{prefix}/{selected}/view",
                    json={
                        "expected_revision": identity,
                        "request_id": str(uuid4()),
                        "filters": existing_filters,
                    },
                )
            except APIError as exc:
                st.error(str(exc))
            else:
                st.rerun()


def _render_dashboard_workspace(
    client,
    thread_id: str,
    prefix: str,
    dashboards: list[dict[str, Any]],
    turns_with_reports: list[dict[str, Any]],
    *,
    react_ui_enabled: bool,
    disabled: bool,
) -> None:
    by_id = {item["dashboard_id"]: item for item in dashboards}
    choice_key = f"dashboard_choice_{thread_id}"
    pending_choice_key = f"pending_dashboard_choice_{thread_id}"
    if pending_choice_key in st.session_state:
        pending_choice = st.session_state.pop(pending_choice_key)
        if pending_choice in by_id:
            st.session_state[choice_key] = pending_choice
    if choice_key in st.session_state and st.session_state[choice_key] not in by_id:
        del st.session_state[choice_key]

    with st.container(horizontal=True, vertical_alignment="bottom"):
        selected = st.selectbox(
            "Dashboard",
            list(by_id),
            format_func=lambda key: (
                f"{by_id[key]['spec']['title']} (v{by_id[key]['version']})"
            ),
            key=choice_key,
        )
        if turns_with_reports and st.button(
            "Save latest report as dashboard",
            key=f"save_dashboard_{thread_id}",
            disabled=disabled,
        ):
            created = client.request(
                "POST",
                prefix,
                json={
                    "run_id": turns_with_reports[-1]["run_id"],
                    "request_id": str(uuid4()),
                },
            )
            st.session_state[pending_choice_key] = created["revision"]["dashboard_id"]
            st.rerun()

    view = client.request("GET", f"{prefix}/{selected}")
    revision = view["revision"]
    identity = revision["revision_id"]
    spec = revision["spec"]
    action = view.get("pending_action")
    controls_disabled = disabled or bool(
        action and action["status"] in {"queued", "running"}
    )

    # Header & action bar
    st.subheader(spec["title"], anchor=False)
    st.caption(f"Version {revision['version']} · Saved {revision['created_at']}")
    if spec.get("description"):
        st.caption(spec["description"])

    edit_key = f"dashboard_edit_mode_{identity}"
    order_state_key = f"dashboard_draft_order_{identity}"
    spans_state_key = f"dashboard_draft_spans_{identity}"
    if order_state_key not in st.session_state:
        st.session_state[order_state_key] = [
            c["id"] for c in view.get("components") or []
        ]
    if spans_state_key not in st.session_state:
        st.session_state[spans_state_key] = {
            c["id"]: int(c.get("span") or 1) for c in view.get("components") or []
        }

    with st.container(horizontal=True, vertical_alignment="center"):
        editing = st.toggle(
            "Edit layout",
            key=edit_key,
            disabled=controls_disabled,
            help="Reorder panels and adjust widths (1/3, 2/3, 3/3) with zero LLM calls",
        )
        if editing:
            if st.button(
                "Save layout",
                key=f"save_layout_top_{identity}",
                type="primary",
                icon=":material/check:",
                disabled=controls_disabled,
            ):
                try:
                    client.request(
                        "POST",
                        f"{prefix}/{selected}/view",
                        json={
                            "expected_revision": identity,
                            "request_id": str(uuid4()),
                            "component_order": st.session_state[order_state_key],
                            "component_spans": st.session_state[spans_state_key],
                        },
                    )
                    st.session_state.pop(edit_key, None)
                except APIError as exc:
                    st.error(str(exc))
                else:
                    st.rerun()
            if st.button(
                "Reset layout",
                key=f"cancel_layout_top_{identity}",
                disabled=controls_disabled,
            ):
                st.session_state.pop(order_state_key, None)
                st.session_state.pop(spans_state_key, None)
                st.session_state.pop(edit_key, None)
                st.rerun()
        with st.popover(
            "Rename",
            icon=":material/edit:",
            disabled=controls_disabled,
        ):
            with st.form(f"dashboard_title_{identity}"):
                new_title = st.text_input(
                    "Dashboard title",
                    spec["title"],
                    key=f"dashboard_title_input_{identity}",
                )
                if st.form_submit_button("Save title", type="primary", disabled=controls_disabled):
                    try:
                        client.request(
                            "POST",
                            f"{prefix}/{selected}/view",
                            json={
                                "expected_revision": identity,
                                "request_id": str(uuid4()),
                                "title": new_title,
                            },
                        )
                    except APIError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
        _render_add_filter_popover(
            client,
            prefix,
            selected,
            revision,
            view,
            controls_disabled=controls_disabled,
        )
        if st.button(
            "Refresh dashboard data",
            key=f"refresh_dashboard_{identity}",
            disabled=controls_disabled,
        ):
            try:
                client.request(
                    "POST",
                    f"{prefix}/{selected}/actions",
                    json={
                        "expected_revision": identity,
                        "request_id": str(uuid4()),
                        "action": "refresh",
                    },
                )
            except APIError as exc:
                st.error(str(exc))
            else:
                st.rerun()
        if revision.get("report_id"):
            st.link_button(
                "Download dashboard report",
                f"{client.base_url}/api/reports/{revision['report_id']}/download",
                icon=":material/download:",
            )
        if react_ui_enabled:
            st.link_button(
                "Open full workspace",
                f"{client.base_url}/workspace/?thread={thread_id}&dashboard={selected}",
                icon=":material/open_in_new:",
            )

    if action and action["status"] == "failed":
        st.warning(action.get("error") or "The dashboard action failed.")
    if controls_disabled:
        st.info(
            "The last committed dashboard remains visible. Complete or resume the current action before changing this view."
        )

    # Filter bar
    title_by_comp_id = {
        c["id"]: c.get("title") or c["id"] for c in view.get("components") or []
    }
    values: dict[str, list[Any]] = {}
    invalid_date_filters: list[str] = []
    declared_filters = view.get("filters") or []
    if declared_filters:
        applied_badges = [
            f"{f['label']}: {', '.join(str(v) for v in revision['applied_filters'][f['id']])}"
            for f in declared_filters
            if revision.get("applied_filters", {}).get(f["id"])
        ]
        if applied_badges:
            st.caption("Applied filters · " + " · ".join(applied_badges))
        with st.form(f"dashboard_filters_{identity}"):
            filter_cols = st.columns(min(len(declared_filters), 3))
            for idx, filtering in enumerate(declared_filters):
                key = filtering["id"]
                current = revision["saved_filter_values"].get(
                    key, revision["applied_filters"].get(key, [])
                )
                with filter_cols[idx % len(filter_cols)]:
                    if filtering["kind"] == "date_range":
                        parsed_dates = [
                            d for d in (_parse_iso_date(v) for v in current) if d is not None
                        ]
                        date_default = (
                            (parsed_dates[0], parsed_dates[-1])
                            if len(parsed_dates) >= 2
                            else (parsed_dates[0], parsed_dates[0])
                            if len(parsed_dates) == 1
                            else ()
                        )
                        selected_dates = st.date_input(
                            filtering["label"],
                            value=date_default,
                            key=f"dashboard_filter_{identity}_{key}",
                            disabled=controls_disabled,
                        )
                        if isinstance(selected_dates, date):
                            values[key] = [selected_dates.isoformat(), selected_dates.isoformat()]
                        elif len(selected_dates) == 1:
                            invalid_date_filters.append(filtering["label"])
                            values[key] = [selected_dates[0].isoformat()]
                        else:
                            values[key] = [d.isoformat() for d in selected_dates]
                    else:
                        options = list(filtering["options"])
                        options.extend(v for v in current if v not in options)
                        values[key] = st.multiselect(
                            filtering["label"],
                            options,
                            default=current,
                            accept_new_options=True,
                            key=f"dashboard_filter_{identity}_{key}",
                            disabled=controls_disabled,
                        )
                    if filtering.get("description"):
                        st.caption(filtering["description"])
                    bound_titles = [
                        title_by_comp_id.get(b["component_id"], b["component_id"])
                        for b in filtering["bindings"]
                    ]
                    st.caption("Applies to: " + ", ".join(bound_titles))
            with st.container(horizontal=True):
                apply = st.form_submit_button(
                    "Apply filters",
                    type="primary",
                    disabled=controls_disabled,
                )
                save_draft = st.form_submit_button(
                    "Save draft choices",
                    disabled=controls_disabled,
                )
                reset = st.form_submit_button(
                    "Reset filters",
                    disabled=controls_disabled,
                )
            if apply:
                if invalid_date_filters:
                    st.error(
                        f"Select both start and end dates for: {', '.join(invalid_date_filters)}."
                    )
                else:
                    try:
                        client.request(
                            "POST",
                            f"{prefix}/{selected}/actions",
                            json={
                                "expected_revision": identity,
                                "request_id": str(uuid4()),
                                "action": "filter",
                                "filter_values": values,
                            },
                        )
                    except APIError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
            if save_draft:
                if invalid_date_filters:
                    st.error(
                        f"Select both start and end dates for: {', '.join(invalid_date_filters)}."
                    )
                else:
                    try:
                        client.request(
                            "POST",
                            f"{prefix}/{selected}/view",
                            json={
                                "expected_revision": identity,
                                "request_id": str(uuid4()),
                                "saved_filter_values": values,
                            },
                        )
                    except APIError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
            if reset:
                try:
                    client.request(
                        "POST",
                        f"{prefix}/{selected}/actions",
                        json={
                            "expected_revision": identity,
                            "request_id": str(uuid4()),
                            "action": "filter",
                            "filter_values": {f["id"]: [] for f in declared_filters},
                        },
                    )
                except APIError as exc:
                    st.error(str(exc))
                else:
                    st.rerun()

    # Arrange components using draft order/spans when editing
    definitions = _dashboard_definition_map(revision)
    raw_components = list(view.get("components") or [])
    if editing:
        comp_by_id = {c["id"]: c for c in raw_components}
        ordered_components = [
            {
                **comp_by_id[cid],
                "span": st.session_state[spans_state_key].get(
                    cid, comp_by_id[cid].get("span", 1)
                ),
            }
            for cid in st.session_state[order_state_key]
            if cid in comp_by_id
        ]
    else:
        ordered_components = raw_components

    # Responsive native Streamlit grid rendering
    for row_kind, row_items in pack_dashboard_rows(ordered_components):
        if row_kind == "metrics" and not editing:
            cols = st.columns(len(row_items))
            for col, comp in zip(cols, row_items, strict=True):
                with col:
                    _render_metric_card(
                        client,
                        prefix,
                        selected,
                        revision,
                        comp,
                        definitions.get(comp["id"]),
                        controls_disabled=controls_disabled,
                    )
        else:
            if len(row_items) == 1 and int(row_items[0].get("span") or 3) == 3:
                _render_component_card(
                    client,
                    prefix,
                    selected,
                    revision,
                    view,
                    row_items[0],
                    definitions.get(row_items[0]["id"]),
                    controls_disabled=controls_disabled,
                    editing=editing,
                    order_state_key=order_state_key,
                    spans_state_key=spans_state_key,
                )
            else:
                weights = [
                    max(1, min(3, int(item.get("span") or 1))) for item in row_items
                ]
                cols = st.columns(weights)
                for col, comp in zip(cols, row_items, strict=True):
                    with col:
                        _render_component_card(
                            client,
                            prefix,
                            selected,
                            revision,
                            view,
                            comp,
                            definitions.get(comp["id"]),
                            controls_disabled=controls_disabled,
                            editing=editing,
                            order_state_key=order_state_key,
                            spans_state_key=spans_state_key,
                        )

    freshness = view.get("freshness") or []
    if freshness:
        with st.expander("Snapshot provenance & freshness", expanded=False):
            for item in freshness:
                st.caption(
                    f"`{item['result_id'][:8]}` · {item['snapshot_kind']} · "
                    f"queried {item['queried_at']} · completeness: {item['completeness']}"
                )


def list_conversation_dashboards(
    client,
    thread_id: str,
) -> list[dict[str, Any]]:
    """Fetch saved dashboards for a conversation."""
    prefix = f"/api/conversations/{thread_id}/dashboards"
    try:
        return client.request("GET", prefix)["dashboards"]
    except (APIError, ValueError) as exc:
        st.error(str(exc))
        return []


def _promote_report_callback(
    client,
    thread_id: str,
    prefix: str,
    run_id: str,
) -> None:
    try:
        created = client.request(
            "POST",
            prefix,
            json={"run_id": run_id, "request_id": f"promote-{run_id}"},
        )
        st.session_state[f"dashboard_choice_{thread_id}"] = created["revision"][
            "dashboard_id"
        ]
        st.session_state[f"workspace_view_mode_{thread_id}"] = "Dashboard"
        st.session_state.pop(f"promote_dashboard_error_{thread_id}", None)
    except (APIError, ValueError) as exc:
        st.session_state[f"promote_dashboard_error_{thread_id}"] = str(exc)


def render_promote_report_to_dashboard(
    client,
    thread_id: str,
    conversation: dict[str, Any],
    *,
    disabled: bool = False,
) -> None:
    """Offer a lightweight 1-click promotion action when reports exist but no dashboard is saved yet."""
    turns_with_reports = [
        turn for turn in conversation["turns"] if turn["answer"].get("report")
    ]
    if not turns_with_reports:
        return
    prefix = f"/api/conversations/{thread_id}/dashboards"
    if err := st.session_state.pop(f"promote_dashboard_error_{thread_id}", None):
        st.error(err)
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption(":material/dashboard_customize: Want live filters and resizable KPI panels?")
        st.button(
            "Save latest report as dashboard",
            key=f"promote_dashboard_{thread_id}",
            icon=":material/add_chart:",
            disabled=disabled,
            on_click=_promote_report_callback,
            args=(client, thread_id, prefix, turns_with_reports[-1]["run_id"]),
        )


def render_dashboards(
    client,
    thread_id: str,
    conversation: dict[str, Any],
    *,
    react_ui_enabled: bool,
    disabled: bool = False,
    dashboards: list[dict[str, Any]] | None = None,
) -> None:
    """Render the interactive Streamlit dashboard canvas."""
    prefix = f"/api/conversations/{thread_id}/dashboards"
    turns_with_reports = [
        turn for turn in conversation["turns"] if turn["answer"].get("report")
    ]
    if dashboards is None:
        dashboards = list_conversation_dashboards(client, thread_id)
    if not dashboards:
        render_promote_report_to_dashboard(
            client, thread_id, conversation, disabled=disabled
        )
        return

    try:
        _render_dashboard_workspace(
            client,
            thread_id,
            prefix,
            dashboards,
            turns_with_reports,
            react_ui_enabled=react_ui_enabled,
            disabled=disabled,
        )
    except (APIError, ValueError) as exc:
        st.error(str(exc))

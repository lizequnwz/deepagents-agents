# A2UI v1.0 wire schema fixture

`create_surface_v1.json` pins the `createSurface` validation rules from the
[official A2UI v1.0 JSON schemas](https://a2ui.org/specification/v1.0/schemas/)
as retrieved on November 16, 2026. The sources are A2UI's
[`agent_to_renderer.json`](https://raw.githubusercontent.com/a2ui-project/a2ui/main/specification/v1_0/json/agent_to_renderer.json)
and [`common_types.json`](https://raw.githubusercontent.com/a2ui-project/a2ui/main/specification/v1_0/json/common_types.json).
They are licensed under [Apache License 2.0](LICENSE).

This excerpt retains the validation keywords for the message and component
fields used by the dashboard. It removes descriptions, unrelated message
definitions and optional metadata and accessibility branches. The two common
component definitions are inlined, and the entry point selects
`CreateSurfaceMessage` directly. The `catalog.json` placeholder still resolves
to the app's own catalog, provided locally by the test.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

When the user types `/graphify`, invoke the `skill` tool with `skill: "graphify"` before doing anything else.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- Dirty graphify-out/ files are expected after hooks or incremental updates; dirty graph files are not a reason to skip graphify. Only skip graphify if the task is about stale or incorrect graph output, or the user explicitly says not to use it.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

## 3X-UI Panel API Docs

- Never hardcode a panel URL, secret base path, username/password, or API token in source code or git-tracked files.
- Every server configured in `.env` (`SERVERS` JSON array) serves its own live OpenAPI specification at `<server_base_url>/panel/api-docs`, where `<server_base_url>` is derived from the server entry's `url` (stripped of trailing `/`) or `{scheme}://{ip}:{port}{base_path}`.
- When 3X-UI panel updates cause bugs (e.g. config creation failures in `app/integrations/xui_api.py` or `app/services/config_service.py`), dynamically fetch `<server_base_url>/panel/api-docs` using the runtime `.env` `SERVERS` entries to verify the current schema, payloads, and endpoints before editing code.
- If a local snapshot (`api-docs-xui-panel.json`) exists in the project root, note that it may contain the panel's secret path under `servers[0].url` and must NOT be committed to git.

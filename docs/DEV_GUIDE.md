# Developer guide (read before writing code)

## Environment (Windows, PowerShell 5.1)
- Fresh shells may not see the new PATH. Prefix commands with:
  `$env:Path = [Environment]::GetEnvironmentVariable('Path','User') + ';' + [Environment]::GetEnvironmentVariable('Path','Machine')`
- Python 3.15 via **uv**. Run everything through uv: `uv run pytest -q`, `uv run python -m ...`.
- Add a dependency: `uv add <pkg>` (only if your brief allows it; say so in your report).
- `&&` does not exist in PowerShell 5.1 — use `;` or `if ($?) { ... }`.

## Layout
```
src/poe2mcp/
  config.py      paths (REPO_ROOT, CONTENT_DIR, RULES_DIR, RAW_DIR, HOME, DB paths), USER_AGENT
  sources.py     registry of external sources + request budgets  (core-owned)
  ratelimit.py   per-source limiter (core-owned)
  http.py        the ONLY network client (core-owned)
  db.py          sqlite connect() + ensure_schema()              (core-owned)
  server.py      MCP server; loads poe2mcp.tools.* modules       (core-owned)
  tools/<x>.py   MCP tools of subsystem x: def register(mcp) -> None
  <subsystem>/   implementation packages (data, pob, craft, kb, trade, prices, items, account, advisor)
tests/           pytest; network tests marked @pytest.mark.network, PoB tests @pytest.mark.pob
data/content/    curated YAML (schema: docs/CONTENT_SCHEMA.md)
data/rules/      machine rules (craft_rules.yaml)
data/raw/        raw dumps (patch notes md, wiki wikitext, user-exported reddit json); not in git:
                 a fresh clone fetches them with `uv run python -m poe2mcp.kb bootstrap`
                 (lists: data/patchnotes_sources.txt, data/wiki_pages.txt)
```

## Rules for every module
1. **Network only via `poe2mcp.http.client()`**: `await client().get("<source_id>", url, policy=..., cache_ttl=...)`.
   Never create your own httpx/requests session. If you need a new host, it must be in `sources.py` —
   you may NOT edit sources.py; ask for it in your report (host, why, proposed budget).
2. **SQLite via `poe2mcp.db.connect(path)`** and `ensure_schema(conn, component, version, ddl)`.
   DB paths come from `poe2mcp.config` (GAME_DB, KB_DB, CACHE_DB, STATE_DB).
3. **MCP tools**: in `src/poe2mcp/tools/<subsystem>.py`:
   ```python
   def register(mcp) -> None:
       @mcp.tool()
       async def my_tool(arg: str, limit: int = 10) -> dict:
           """First line = what it answers. Then: args meaning, what the result contains."""
   ```
   MCP SDK is **2.x** (`MCPServer`, formerly FastMCP) — use only the `@mcp.tool()` decorator you
   are given; do not import `mcp.server.fastmcp` (does not exist in 2.x).
   Tool results: compact JSON-able dicts. **Context budget matters**: default limits small
   (5-20 items), truncate long text, offer `detail=True` / pagination. Every fact-bearing result
   includes `patch`, `source` and `confidence` where available.
4. **Tests**: in-process tool calls work: `await server.mcp.call_tool("name", {...})`.
   Unit tests must not hit the network (use respx or fixtures in `tests/fixtures/`).
   Real-network smoke tests: mark `@pytest.mark.network` (deselected by default, run with
   `uv run pytest -m network`).
5. **No new environment variables.** Constants go in code. `POE2MCP_HOME` is the only env var.
6. **Secrets** (POESESSID): only via `keyring`; never logged, never returned by a tool.
7. Style: type hints, docstrings that explain *why*, no dead code, no speculative abstractions.
8. Do not edit files outside your brief's ownership list. Need a change elsewhere → report it.
9. Do not commit; the orchestrator commits after acceptance.

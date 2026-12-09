"""MCP entry point.

Each subsystem ships a module under poe2mcp.tools with `register(mcp: MCPServer) -> None`.
Uses MCP Python SDK 2.x (`MCPServer`, formerly FastMCP). A module that fails to import is
reported on stderr and skipped, so one broken subsystem never takes the whole server down.
"""

from __future__ import annotations

import importlib
import sys
import traceback

from mcp.server.mcpserver import MCPServer

from poe2mcp import __version__

INSTRUCTIONS = """\
Path of Exile 2 assistant. Facts come from game data, Path of Building calculations, patch
notes and curated sources — never answer PoE2 questions from PoE1 memory.

Workflow for any non-trivial question:
0. Once per session: `data_status` (game data version; run `data_refresh` if stale/empty, then
   `data_refresh(only='weights')` so crafting has mod weights). Around a patch or league launch:
   `readiness_status` (data, PoB engine, weights, patch notes, leagues — each with its fix).
1. Call `context_plan` with the user's question: it returns which tools to call and in what order.
2. Ground every claim in tool output. Each knowledge entry carries `patch` and `confidence`;
   say so when something is unverified or from an older patch.
3. For builds: load the build (`build_load`), read `build_summary`, then use what-if tools
   before recommending changes. Quote numbers from PoB, not estimates.
4. Crafting probabilities depend on estimated mod weights — report ranges, not false precision.
5. Network tools obey per-source request budgets (`rate_limits`). Do not loop trade searches.
"""

TOOL_MODULES = [
    "poe2mcp.tools.meta",        # rate_limits, server_status
    "poe2mcp.tools.playbook",    # context_plan + MCP prompts
    "poe2mcp.tools.gamedata",    # game_lookup, mod/base/gem/tree queries
    "poe2mcp.tools.kb",          # mechanics_explain, kb_search, traps
    "poe2mcp.tools.build",       # PoB-backed build tools
    "poe2mcp.tools.craft",       # crafting engine
    "poe2mcp.tools.items",       # item_parse, item_evaluate
    "poe2mcp.tools.trade",       # trade search / exchange
    "poe2mcp.tools.prices",      # poe.ninja prices
    "poe2mcp.tools.advisor",     # farming / progression advice
    "poe2mcp.tools.account",     # POESESSID login, characters
    "poe2mcp.tools.guides",      # guide_import, guide_compare
    "poe2mcp.tools.impact",      # build_patch_impact
]

mcp = MCPServer(name="poe2", title="Path of Exile 2 assistant", version=__version__,
                instructions=INSTRUCTIONS)

LOADED: list[str] = []
FAILED: dict[str, str] = {}


def _slim(node):
    """Drop schema noise that every MCP client loads into the model's context on connect:
    pydantic titles, `"default": null`, and `anyOf: [X, null]` for optional args. Argument
    validation uses the tool's pydantic model, not this advertised schema, so it is unaffected."""
    if isinstance(node, dict):
        node.pop("title", None)
        if "default" in node and node["default"] is None:
            node.pop("default")
        any_of = node.get("anyOf")
        if isinstance(any_of, list):
            rest = [s for s in any_of if not (isinstance(s, dict) and s.get("type") == "null")]
            if len(rest) == 1 and len(rest) < len(any_of):
                node.pop("anyOf")
                for k, v in rest[0].items():
                    node.setdefault(k, v)
        for v in list(node.values()):
            _slim(v)
    elif isinstance(node, list):
        for v in node:
            _slim(v)
    return node


def _slim_tool_schemas() -> None:
    for tool in mcp._tool_manager._tools.values():
        _slim(tool.parameters)


def load_modules() -> None:
    _load_modules()
    _slim_tool_schemas()


def _load_modules() -> None:
    for name in TOOL_MODULES:
        if name in LOADED or name in FAILED:
            continue
        try:
            mod = importlib.import_module(name)
            mod.register(mcp)
            LOADED.append(name)
        except ModuleNotFoundError as e:
            if e.name == name:          # module not written yet — not an error
                continue
            FAILED[name] = traceback.format_exc()
            print(f"[poe2mcp] failed to load {name}: {e}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 — isolate subsystem failures
            FAILED[name] = traceback.format_exc()
            print(f"[poe2mcp] failed to load {name}: {e}", file=sys.stderr)


_ARG_NAMES: dict[str, set[str]] = {}
_original_call_tool = mcp.call_tool


async def _strict_call_tool(name, arguments, context=None):
    """Reject misspelled arguments instead of silently ignoring them: an agent that passes
    `group=` where the tool expects `groups=` must learn it, not get unfiltered output."""
    if not _ARG_NAMES:
        for t in await mcp.list_tools():
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
            _ARG_NAMES[t.name] = set((schema.get("properties") or {}).keys())
    valid = _ARG_NAMES.get(name)
    if valid is not None:
        unknown = sorted(set(arguments or {}) - valid)
        if unknown:
            from mcp.server.mcpserver.exceptions import ToolError

            raise ToolError(f"{name}: unknown argument(s) {unknown}; valid: {sorted(valid)}")
    return await _original_call_tool(name, arguments, context)


mcp.call_tool = _strict_call_tool  # instance override; the protocol handler calls self.call_tool


def main() -> None:
    load_modules()
    mcp.run("stdio")


if __name__ == "__main__":
    main()

"""Call MCP tools from the command line — for agents/tests that cannot attach the MCP server.

  uv run python -m poe2mcp.cli list
  uv run python -m poe2mcp.cli call <tool> '{"arg": 1}'
  uv run python -m poe2mcp.cli call <tool> @args.json

Runs the same in-process server object the stdio entry point uses, so behaviour is identical.
Output is the tool's JSON result (pretty-printed) on stdout.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path


def _to_jsonable(result):
    # MCP SDK 2.x returns a CallToolResult (content blocks + optional structured_content).
    if hasattr(result, "content") and hasattr(result, "is_error"):
        if getattr(result, "structured_content", None) is not None:
            return result.structured_content
        out = _to_jsonable(list(result.content))
        return {"error": out} if result.is_error else out
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        if structured is not None:
            return structured
        result = content
    if isinstance(result, list):
        out = []
        for block in result:
            text = getattr(block, "text", None)
            if text is not None:
                try:
                    out.append(json.loads(text))
                except ValueError:
                    out.append(text)
            else:
                out.append(str(block))
        return out[0] if len(out) == 1 else out
    if hasattr(result, "model_dump"):
        return result.model_dump()
    return result


async def _main(argv: list[str]) -> int:
    from poe2mcp import server

    server.load_modules()
    if server.FAILED:
        print(json.dumps({"module_load_errors": {k: v.splitlines()[-1] for k, v in server.FAILED.items()}}),
              file=sys.stderr)
    if not argv or argv[0] == "list":
        tools = await server.mcp.list_tools()
        for t in sorted(tools, key=lambda t: t.name):
            first = (t.description or "").strip().splitlines()[0] if t.description else ""
            print(f"{t.name}: {first}")
            if len(argv) > 1 and argv[1] == "-v":
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
                print("   args:", json.dumps(schema.get("properties", {}), ensure_ascii=False))
        return 0
    if argv[0] == "login":
        # Private login: the cookie is typed into the terminal, never into a chat transcript.
        if len(argv) > 1 or not sys.stdin.isatty():
            print("usage: uv run python -m poe2mcp.cli login   (interactive terminal only; asks for "
                  "POESESSID with hidden input and stores it in the OS keyring: Windows Credential Manager, macOS Keychain, Linux Secret Service)")
            return 0 if len(argv) > 1 and argv[1] in ("-h", "--help") else 2
        import getpass

        from poe2mcp.account import api, session

        value = getpass.getpass("POESESSID (input hidden): ").strip()
        session.set_poesessid(value)
        try:
            chars = await api.list_characters()
        except Exception as e:  # noqa: BLE001
            print(f"Stored, but verification failed: {str(e)[:200]}")
            return 1
        print(f"OK: stored in the OS keyring; {len(chars)} PoE2 characters visible.")
        return 0
    if argv[0] == "call" and len(argv) >= 2:
        raw = argv[2] if len(argv) > 2 else "{}"
        if raw.startswith("@"):
            # utf-8-sig: PowerShell's Set-Content/Out-File write a BOM.
            raw = Path(raw[1:]).read_text(encoding="utf-8-sig")
        args = json.loads(raw)
        try:
            result = await server.mcp.call_tool(argv[1], args)
        except Exception as e:  # noqa: BLE001 — agents need a short message, not a traceback
            print(json.dumps({"error": f"{type(e).__name__}: {e}"[:1500]}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(_to_jsonable(result), ensure_ascii=False, indent=2, default=str))
        return 0
    print(__doc__)
    return 2


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(asyncio.run(_main(sys.argv[1:])))


if __name__ == "__main__":
    main()

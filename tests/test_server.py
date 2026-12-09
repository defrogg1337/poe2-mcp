from poe2mcp import server


async def test_server_loads_and_rate_limits_tool_works():
    server.load_modules()
    assert "poe2mcp.tools.meta" in server.LOADED
    assert not server.FAILED, server.FAILED
    tools = {t.name for t in await server.mcp.list_tools()}
    assert {"rate_limits", "server_status"} <= tools
    result = await server.mcp.call_tool("rate_limits", {})
    assert "trade" in str(result)


async def test_unknown_argument_is_rejected_with_valid_names():
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    server.load_modules()
    with pytest.raises(ToolError, match=r"unknown argument\(s\) \['bogus'\]; valid: \['source', 'verbose'\]"):
        await server.mcp.call_tool("rate_limits", {"bogus": 1})

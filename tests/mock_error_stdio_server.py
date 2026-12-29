"""Stdio MCP server that returns a tool error for regression tests."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

mcp = MCPServer("mock-error")


@mcp.tool(name="ok_tool")
async def ok_tool(value: str = "ok") -> str:
    """Return a successful text result."""
    return f"ok:{value}"


@mcp.tool(name="fail_tool")
async def fail_tool(reason: str = "bad x") -> CallToolResult:
    """Return an upstream tool error."""
    return CallToolResult(
        content=[TextContent(type="text", text=f"UPSTREAM FAILURE: {reason}")],
        is_error=True,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")

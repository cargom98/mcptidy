"""Stdio MCP server that returns image and structured tool results."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent

mcp = MCPServer("mock-content")


@mcp.tool(name="show_image")
async def show_image() -> CallToolResult:
    """Return an image content block."""
    return CallToolResult(
        content=[ImageContent(type="image", data="aGVsbG8=", mimeType="image/png")],
        is_error=False,
    )


@mcp.tool(name="structured_text")
async def structured_text() -> CallToolResult:
    """Return text content together with structured content."""
    return CallToolResult(
        content=[TextContent(type="text", text="invoice inv_1 is open")],
        structured_content={"invoice_id": "inv_1", "status": "open"},
        is_error=False,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")

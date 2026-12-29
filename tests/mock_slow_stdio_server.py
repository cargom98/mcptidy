"""Stdio MCP server with a tool that sleeps, used for call-timeout tests."""

from __future__ import annotations

import argparse
import asyncio

from mcp.server.mcpserver import MCPServer


def build_server(delay: float) -> MCPServer:
    mcp = MCPServer("mock-slow")

    @mcp.tool(name="slow_tool")
    async def slow_tool(label: str = "done") -> str:
        """Sleep, then return a label."""
        await asyncio.sleep(delay)
        return f"slow:{label}"

    @mcp.tool(name="fast_tool")
    async def fast_tool() -> str:
        """Return immediately."""
        return "fast:ok"

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=float, default=2.0)
    args = parser.parse_args()
    build_server(args.delay).run(transport="stdio")


if __name__ == "__main__":
    main()

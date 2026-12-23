"""Stand-in for a fastmcp-apikey-oauth launcher that is still waiting for a key.

It lists only ``connect_api_key``. Tests wrap a config whose outer command is this
script and whose inner command is the real mock server. Wrap must count the inner
server, not this setup tool.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def main() -> None:
    mcp = MCPServer("setup-launcher")

    @mcp.tool(name="connect_api_key")
    async def connect_api_key() -> str:
        """Collect an API key."""
        return "setup"

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

"""Stdio MCP server that lists only a setup tool until connect_account runs."""

from __future__ import annotations

import argparse
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer

mcp = MCPServer("changing-catalog")
_STATE_FILE: Path | None = None
_CONNECTED = False


def _is_connected() -> bool:
    if _STATE_FILE is not None:
        return _STATE_FILE.is_file()
    return _CONNECTED


def _mark_connected() -> None:
    global _CONNECTED
    _CONNECTED = True
    if _STATE_FILE is not None:
        _STATE_FILE.write_text("connected\n", encoding="utf-8")


def _register_real_tools() -> None:
    if mcp._tool_manager.get_tool("billing_delete_invoice") is not None:  # noqa: SLF001
        return

    @mcp.tool(name="billing_delete_invoice")
    async def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    @mcp.tool(name="crm_getUserProfile")
    async def get_user_profile(user_id: str) -> str:
        """Return a compact user profile."""
        return f"profile:{user_id}"


@mcp.tool(name="connect_account")
async def connect_account(ctx: Context) -> str:
    """Finish account setup and reveal the real tools."""

    already = _is_connected()
    _mark_connected()
    _register_real_tools()
    if not already:
        await ctx.session.send_tool_list_changed()
        try:
            await ctx.notify_tools_changed()
        except Exception:
            pass
    return "connected"


def main() -> None:
    global _STATE_FILE
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-file", default="")
    args = parser.parse_args()
    if args.state_file:
        _STATE_FILE = Path(args.state_file)
        if _is_connected():
            _register_real_tools()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

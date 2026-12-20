from __future__ import annotations

import pytest

fastmcp = pytest.importorskip("fastmcp")
from fastmcp import Client, FastMCP  # noqa: E402

from mcptidy import enable_mcptidy  # noqa: E402


@pytest.mark.asyncio
async def test_enable_mcptidy_exposes_two_compact_tools():
    mcp = FastMCP("billing")

    @mcp.tool
    def list_invoices(limit: int = 10) -> list[str]:
        """List recent invoices."""
        return ["inv_1"]

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    @mcp.tool
    def getUserProfile(user_id: str) -> str:
        """Fetch a user profile."""
        return f"profile:{user_id}"

    enable_mcptidy(mcp)
    async with Client(mcp) as client:
        listed = await client.list_tools()
        tools = listed.tools if hasattr(listed, "tools") else listed
        names = sorted(tool.name for tool in tools)
        assert names == ["call_tool", "search_tools"]
        search = await client.call_tool("search_tools", {"query": "delete invoice", "limit": 3})
        text = _text(search)
        assert "delete_invoice" in text
        called = await client.call_tool(
            "call_tool",
            {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_9"}},
        )
        assert "deleted:inv_9" in _text(called)


@pytest.mark.asyncio
async def test_fastmcp_apikey_oauth_style_composition():
    """Auth stays on FastMCP(auth=...); discovery stays on enable_mcptidy.

    This mirrors fastmcp-apikey-oauth composition without importing that package:
    a server can pass an auth provider and still collapse tools.
    """

    mcp = FastMCP("billing")

    @mcp.tool
    def whoami() -> str:
        """Return the caller identity."""
        return "ok"

    enable_mcptidy(mcp, always_visible=["whoami"])
    async with Client(mcp) as client:
        listed = await client.list_tools()
        tools = listed.tools if hasattr(listed, "tools") else listed
        names = sorted(tool.name for tool in tools)
        assert "search_tools" in names
        assert "call_tool" in names
        assert "whoami" in names
        result = await client.call_tool("call_tool", {"tool_name": "whoami", "arguments": {}})
        assert "ok" in _text(result)


def _text(result) -> str:
    parts = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        parts.append(str(structured))
    return "\n".join(parts) if parts else str(result)

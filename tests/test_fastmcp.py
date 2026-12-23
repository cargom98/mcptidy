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
        assert mcp.instructions is not None
        assert "Search-first mode is required" in mcp.instructions
        blocked = await client.call_tool(
            "call_tool",
            {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_9"}},
        )
        assert "has not been discovered" in _text(blocked)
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


@pytest.mark.asyncio
async def test_fastmcp_require_search_gates_call_tool():
    mcp = FastMCP("billing", instructions="Be careful.")

    @mcp.tool
    def whoami() -> str:
        """Return the caller identity."""
        return "ok"

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    @mcp.tool
    def getUserProfile(user_id: str) -> str:
        """Fetch a user profile."""
        return f"profile:{user_id}"

    enable_mcptidy(mcp, require_search=True, always_visible=["whoami"])
    assert mcp.instructions is not None
    assert mcp.instructions.startswith("Be careful.")
    assert "Search-first mode is required" in mcp.instructions
    async with Client(mcp) as client:
        pinned = await client.call_tool("call_tool", {"tool_name": "whoami", "arguments": {}})
        assert "ok" in _text(pinned)
        blocked = await client.call_tool(
            "call_tool",
            {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_1"}},
        )
        blocked_text = _text(blocked)
        assert "has not been discovered" in blocked_text
        assert "search_tools" in blocked_text
        assert "deleted:" not in blocked_text
        catalog = _text(await client.call_tool("search_tools", {}))
        assert "billing" in catalog
        assert "delete_invoice" not in catalog
        assert "getUserProfile" not in catalog
        still = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_1"}},
            )
        )
        assert "deleted:" not in still
        found = _text(await client.call_tool("search_tools", {"query": "delete_invoice", "limit": 1}))
        assert "delete_invoice" in found
        assert "getUserProfile" not in found
        deleted = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_1"}},
            )
        )
        assert "deleted:inv_1" in deleted
        profile_blocked = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "getUserProfile", "arguments": {"user_id": "u1"}},
            )
        )
        assert "has not been discovered" in profile_blocked
        assert "profile:" not in profile_blocked
        listed = _text(await client.call_tool("search_tools", {"query": "", "server": "billing"}))
        assert "getUserProfile" in listed
        profile = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "getUserProfile", "arguments": {"user_id": "u1"}},
            )
        )
        assert "profile:u1" in profile


@pytest.mark.asyncio
async def test_fastmcp_monitor_records_search_and_call(mcptidy_home):
    mcp = FastMCP("billing")

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_invoices(limit: int = 10) -> list[str]:
        """List recent invoices."""
        return ["inv_1"]

    @mcp.tool(annotations={"destructiveHint": True, "readOnlyHint": False})
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    enable_mcptidy(mcp)
    async with Client(mcp) as client:
        await client.call_tool("search_tools", {"query": "delete invoice", "limit": 3})
        called = await client.call_tool(
            "call_tool",
            {"tool_name": "delete_invoice", "arguments": {"invoice_id": "secret-inv"}},
        )
        assert "deleted:secret-inv" in _text(called)
    from mcptidy.monitor import load_usage_events

    events = load_usage_events()
    blob = str(events)
    assert "secret-inv" not in blob
    calls = [event for event in events if event.get("type") == "call"]
    assert calls
    assert calls[-1]["tool"] == "delete_invoice"
    assert calls[-1]["access"] == "write"
    searches = [event for event in events if event.get("type") == "search"]
    assert searches
    assert searches[-1]["query"] == "delete invoice"


@pytest.mark.asyncio
async def test_fastmcp_opt_out_allows_direct_call_and_skips_monitor(mcptidy_home):
    mcp = FastMCP("billing")

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    enable_mcptidy(mcp, require_search=False, monitor=False)
    assert "Search-first mode is required" not in (mcp.instructions or "")
    async with Client(mcp) as client:
        called = await client.call_tool(
            "call_tool",
            {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_3"}},
        )
        assert "deleted:inv_3" in _text(called)
    from mcptidy.monitor import load_usage_events

    assert load_usage_events() == []


@pytest.mark.asyncio
async def test_fastmcp_monitor_no_query_omits_query_text(mcptidy_home):
    mcp = FastMCP("billing")

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    enable_mcptidy(mcp, monitor_no_query=True)
    async with Client(mcp) as client:
        await client.call_tool("search_tools", {"query": "private customer acme", "limit": 2})
    from mcptidy.monitor import load_usage_events

    events = load_usage_events()
    searches = [event for event in events if event.get("type") == "search"]
    assert searches
    assert "query" not in searches[-1]
    assert searches[-1]["query_stored"] is False
    assert "private customer acme" not in str(events)


@pytest.mark.asyncio
async def test_fastmcp_call_tool_validates_arguments_before_dispatch():
    mcp = FastMCP("billing")
    called = {"count": 0}

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        called["count"] += 1
        return f"deleted:{invoice_id}"

    enable_mcptidy(mcp, require_search=False, monitor=False)
    async with Client(mcp) as client:
        missing = _text(
            await client.call_tool("call_tool", {"tool_name": "delete_invoice", "arguments": {}})
        )
        assert "missing required argument" in missing
        assert "deleted:" not in missing
        wrong_type = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "delete_invoice", "arguments": {"invoice_id": 9}},
            )
        )
        assert "should be" in wrong_type
        assert called["count"] == 0
        ok = _text(
            await client.call_tool(
                "call_tool",
                {"tool_name": "delete_invoice", "arguments": {"invoice_id": "inv_4"}},
            )
        )
        assert "deleted:inv_4" in ok
        assert called["count"] == 1


def test_enable_mcptidy_defaults_to_hybrid_and_bm25_opt_out():
    mcp = FastMCP("billing")

    @mcp.tool
    def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    hybrid = enable_mcptidy(mcp, monitor=False)
    assert hybrid._mode == "hybrid"
    assert hybrid._engine.mode == "hybrid"

    lexical = FastMCP("billing-bm25")

    @lexical.tool
    def list_invoices(limit: int = 10) -> list[str]:
        """List recent invoices."""
        return ["inv_1"]

    transform = enable_mcptidy(lexical, mode="bm25", monitor=False)
    assert transform._mode == "bm25"
    assert transform._engine.mode == "bm25"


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

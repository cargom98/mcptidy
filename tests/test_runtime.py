from __future__ import annotations

import pytest
from mcp import Client

from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec
from mcptidy.runtime import ProxyRuntime, build_mcp_server


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def _tool(server: str, name: str, description: str) -> IndexedTool:
    return IndexedTool(
        server=server,
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )


def _runtime_with_servers() -> ProxyRuntime:
    runtime = ProxyRuntime({"github": _spec("github"), "billing": _spec("billing"), "slack": _spec("slack")})
    tools = [
        _tool("github", "create_issue", "Create a GitHub issue"),
        _tool("github", "list_pull_requests", "List pull requests"),
        _tool("billing", "delete_invoice", "Delete an invoice by id"),
    ]
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    runtime._clients = {"github": object(), "billing": object()}
    runtime.errors = {"slack": "connection refused"}
    return runtime


def test_instructions_list_connected_and_unavailable_servers():
    runtime = _runtime_with_servers()
    text = runtime.format_instructions()
    assert "search_tools" in text
    assert "call_tool" in text
    assert "github (2 tools, connected)" in text
    assert "billing (1 tool, connected)" in text
    assert "slack (0 tools, unavailable: connection refused)" in text
    mcp = build_mcp_server(runtime)
    assert mcp.instructions == text


@pytest.mark.asyncio
async def test_empty_query_lists_wrapped_servers():
    runtime = _runtime_with_servers()
    omitted = await runtime.search_tools()
    blank = await runtime.search_tools("   ")
    assert omitted == blank
    assert "github (2 tools, connected)" in omitted
    assert "billing (1 tool, connected)" in omitted
    assert "slack (0 tools, unavailable: connection refused)" in omitted
    assert 'server="<name>"' in omitted
    assert "keywords" in omitted


@pytest.mark.asyncio
async def test_empty_query_with_server_lists_that_servers_tools():
    runtime = _runtime_with_servers()
    listed = await runtime.search_tools("", limit=5, server="github")
    assert "github/create_issue" in listed
    assert "github/list_pull_requests" in listed
    assert "billing/delete_invoice" not in listed
    missing = await runtime.search_tools("", server="missing")
    assert "Unknown server 'missing'" in missing
    assert "github" in missing
    unavailable = await runtime.search_tools("  ", server="slack")
    assert "unavailable" in unavailable
    assert "connection refused" in unavailable


@pytest.mark.asyncio
async def test_keyword_search_still_filters_and_reports_unavailable():
    runtime = _runtime_with_servers()
    hits = await runtime.search_tools("delete invoice", limit=3)
    assert "delete_invoice" in hits
    assert "Unavailable servers: slack (connection refused)" in hits


@pytest.mark.asyncio
async def test_tools_list_still_exposes_exactly_two_tools():
    runtime = _runtime_with_servers()
    mcp = build_mcp_server(runtime)
    async with Client(mcp) as client:
        listed = await client.list_tools()
        names = sorted(tool.name for tool in listed.tools)
        assert names == ["call_tool", "search_tools"]
        assert client.instructions == runtime.format_instructions()
        search = listed.tools[[tool.name for tool in listed.tools].index("search_tools")]
        schema = search.input_schema if hasattr(search, "input_schema") else search.inputSchema
        if hasattr(schema, "model_dump"):
            schema = schema.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert "query" not in (schema.get("required") or [])
        catalog = await client.call_tool("search_tools", {})
        text = "".join(getattr(block, "text", "") or "" for block in (catalog.content or []))
        assert "github (2 tools, connected)" in text
        filtered = await client.call_tool("search_tools", {"query": "", "server": "billing"})
        filtered_text = "".join(getattr(block, "text", "") or "" for block in (filtered.content or []))
        assert "billing/delete_invoice" in filtered_text

from __future__ import annotations

import json

import pytest
from mcp import Client
from tests.helpers import result_is_error, result_text

from mcptidy.catalog import IndexedTool
from mcptidy.cli import main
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


class _FakeUpstream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> object:
        self.calls.append((name, dict(arguments)))
        block = type("Block", (), {"text": f"called:{name}"})()
        return type("Result", (), {"content": [block], "structured_content": None})()


def _strict_runtime() -> tuple[ProxyRuntime, _FakeUpstream]:
    upstream = _FakeUpstream()
    runtime = ProxyRuntime(
        {"github": _spec("github"), "billing": _spec("billing")},
        require_search=True,
    )
    tools = [
        _tool("github", "create_issue", "Create a GitHub issue"),
        _tool("github", "list_pull_requests", "List pull requests"),
        _tool("billing", "delete_invoice", "Delete an invoice by id"),
    ]
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    runtime._clients = {"github": upstream, "billing": upstream}
    return runtime, upstream


@pytest.mark.asyncio
async def test_require_search_off_allows_direct_call():
    upstream = _FakeUpstream()
    runtime = _runtime_with_servers()
    runtime._clients = {"github": upstream, "billing": upstream}
    result = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert result_text(result) == "called:delete_invoice"
    assert result_is_error(result) is False
    assert upstream.calls == [("delete_invoice", {"id": "inv_1"})]


@pytest.mark.asyncio
async def test_require_search_rejects_undiscovered_without_upstream_call():
    runtime, upstream = _strict_runtime()
    blocked = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    blocked_text = result_text(blocked)
    assert "has not been discovered" in blocked_text
    assert "search_tools" in blocked_text
    assert "invoice_id" not in blocked_text
    assert "id:" not in blocked_text
    assert result_is_error(blocked) is True
    assert upstream.calls == []
    unknown = await runtime.call_tool("billing/missing_tool", {"id": "x"})
    unknown_text = result_text(unknown)
    assert "Unknown tool" in unknown_text
    assert "search_tools" in unknown_text
    assert "create_issue(" not in unknown_text
    assert result_is_error(unknown) is True
    assert upstream.calls == []


@pytest.mark.asyncio
async def test_empty_search_does_not_unlock_tools():
    runtime, upstream = _strict_runtime()
    catalog = await runtime.search_tools()
    blank = await runtime.search_tools(query="", server=None)
    whitespace = await runtime.search_tools("   ")
    assert catalog == blank == whitespace
    assert "github" in catalog
    assert "billing" in catalog
    assert "create_issue" not in catalog
    assert "delete_invoice" not in catalog
    blocked = await runtime.call_tool("delete_invoice", {"id": "inv_1"})
    assert "has not been discovered" in result_text(blocked)
    assert result_is_error(blocked) is True
    assert upstream.calls == []


@pytest.mark.asyncio
async def test_query_and_server_search_unlock_returned_tools():
    runtime, upstream = _strict_runtime()
    found = await runtime.search_tools("create_issue", limit=1)
    assert "github/create_issue" in found
    assert "delete_invoice" not in found
    assert "list_pull_requests" not in found
    created = await runtime.call_tool("create_issue", {"id": "i1"})
    assert result_text(created) == "called:create_issue"
    assert result_is_error(created) is False
    still_locked = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert "has not been discovered" in result_text(still_locked)
    assert result_is_error(still_locked) is True
    listed = await runtime.search_tools(server="billing")
    assert "billing/delete_invoice" in listed
    assert "github/create_issue" not in listed
    deleted = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert result_text(deleted) == "called:delete_invoice"
    partial = await runtime.search_tools(query="", server="github", limit=1)
    assert "github/create_issue" in partial
    assert "github/list_pull_requests" not in partial
    locked_rest = await runtime.call_tool("github/list_pull_requests", {"id": "1"})
    assert "has not been discovered" in result_text(locked_rest)
    invalid = await runtime.call_tool("billing/delete_invoice", {})
    assert "missing required argument" in result_text(invalid)
    assert result_is_error(invalid) is True
    assert upstream.calls == [
        ("create_issue", {"id": "i1"}),
        ("delete_invoice", {"id": "inv_1"}),
    ]


def test_require_search_instructions_name_the_rule():
    runtime, _upstream = _strict_runtime()
    text = runtime.format_instructions()
    assert "Search-first mode is required" in text
    assert "github" in text
    assert "billing" in text
    mcp = build_mcp_server(runtime)
    assert mcp.instructions == text
    plain = _runtime_with_servers()
    assert "Search-first mode is required" not in plain.format_instructions()


def test_serve_and_proxy_pass_require_search(monkeypatch):
    seen: list[bool] = []

    async def fake_run(runtime: ProxyRuntime) -> None:
        seen.append(runtime.require_search)

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    monkeypatch.setattr("mcptidy.runtime.servers_from_profile", lambda profile: {})
    monkeypatch.setattr(
        "mcptidy.runtime.selection_from_profile",
        lambda profile: type("Selection", (), {"enabled_tools": None, "disabled_tools": {}})(),
    )
    assert main(["serve", "--profile", "default", "--require-search"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth", "--require-search"]) == 0
    assert main(["serve", "--profile", "default"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth"]) == 0
    assert main(["serve", "--profile", "default", "--no-require-search"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth", "--no-require-search"]) == 0
    assert seen == [True, True, True, True, False, False]


def test_legacy_serve_args_without_flags_use_new_defaults(monkeypatch, mcptidy_home):
    """Older wrapped mcp.json entries omit --require-search/--monitor; serve defaults them on."""

    seen: list[tuple[bool, bool]] = []

    async def fake_run(runtime: ProxyRuntime) -> None:
        seen.append((runtime.require_search, runtime.monitor.enabled))

    profile = {
        "name": "legacy",
        "wrapped_servers": {"github": {"command": "unused"}},
        "require_search": False,
        "monitor": False,
    }
    profile_file = mcptidy_home / "profiles" / "legacy.json"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(json.dumps(profile), encoding="utf-8")

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    assert main(["serve", "--profile", "legacy"]) == 0
    assert seen == [(True, True)]

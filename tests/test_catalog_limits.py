from __future__ import annotations

from types import SimpleNamespace

import pytest

from mcptidy.catalog import bound_listed_tool, serialize_listed_tool, tool_from_mcp
from mcptidy.config import ServerSpec
from mcptidy.limits import (
    MAX_DESCRIPTION_CHARS,
    MAX_LIST_PAGES,
    MAX_SCHEMA_BYTES,
    MAX_TOOL_NAME_CHARS,
    MAX_TOOLS_PER_SERVER,
    MAX_TOTAL_TOOLS,
)
from mcptidy.runtime import ProxyRuntime
from mcptidy.upstream import list_all_tools


def _tool(name: str, description: str = "ok", schema: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=description,
        title=None,
        input_schema=schema or {"type": "object", "properties": {"id": {"type": "string"}}},
        annotations=None,
    )


class _Page:
    def __init__(self, tools, next_cursor=None) -> None:
        self.tools = tools
        self.next_cursor = next_cursor


class _PagingClient:
    def __init__(self, pages: list[_Page]) -> None:
        self.pages = pages
        self.calls = 0

    async def list_tools(self, cursor=None):
        index = self.calls
        self.calls += 1
        if index >= len(self.pages):
            return _Page([])
        return self.pages[index]


@pytest.mark.asyncio
async def test_list_all_tools_stops_after_page_cap():
    pages = [_Page([_tool(f"tool_{index}")], next_cursor=str(index + 1)) for index in range(MAX_LIST_PAGES + 5)]
    pages[-1].next_cursor = None
    client = _PagingClient(pages)
    listed = await list_all_tools(client)
    assert client.calls == MAX_LIST_PAGES
    assert len(listed) == MAX_LIST_PAGES
    assert listed[0].name == "tool_0"


@pytest.mark.asyncio
async def test_list_all_tools_truncates_oversized_server_catalog():
    tools = [_tool(f"tool_{index:04d}") for index in range(MAX_TOOLS_PER_SERVER + 25)]
    client = _PagingClient([_Page(tools)])
    listed = await list_all_tools(client)
    assert len(listed) == MAX_TOOLS_PER_SERVER
    assert listed[-1].name == f"tool_{MAX_TOOLS_PER_SERVER - 1:04d}"


@pytest.mark.asyncio
async def test_list_all_tools_stops_on_repeated_cursor():
    client = _PagingClient(
        [
            _Page([_tool("one")], next_cursor="loop"),
            _Page([_tool("two")], next_cursor="loop"),
        ]
    )
    listed = await list_all_tools(client)
    assert [tool.name for tool in listed] == ["one", "two"]
    assert client.calls == 2


@pytest.mark.asyncio
async def test_list_all_tools_clips_descriptions_and_skips_bad_tools():
    huge_schema = {
        "type": "object",
        "properties": {f"field_{i}": {"type": "string", "description": "x" * 80} for i in range(400)},
    }
    client = _PagingClient(
        [
            _Page(
                [
                    _tool("keep", description="d" * (MAX_DESCRIPTION_CHARS + 50)),
                    _tool("n" * (MAX_TOOL_NAME_CHARS + 1)),
                    _tool("huge", schema=huge_schema),
                    _tool(""),
                ]
            )
        ]
    )
    listed = await list_all_tools(client)
    assert [tool.name for tool in listed] == ["keep"]
    assert listed[0].description is not None
    assert len(listed[0].description) == MAX_DESCRIPTION_CHARS
    dumped = serialize_listed_tool(listed[0])
    assert len(dumped["description"]) == MAX_DESCRIPTION_CHARS


def test_bound_listed_tool_rejects_oversized_schema():
    schema = {"type": "object", "description": "x" * (MAX_SCHEMA_BYTES + 10)}
    assert bound_listed_tool(_tool("wide", schema=schema)) is None
    indexed = tool_from_mcp("demo", _tool("wide", schema=schema))
    assert indexed.input_schema == {}


@pytest.mark.asyncio
async def test_runtime_enforces_total_tool_cap(monkeypatch):
    runtime = ProxyRuntime(
        {
            "alpha": ServerSpec(name="alpha", raw={"command": "unused"}, transport="stdio", command="unused"),
            "beta": ServerSpec(name="beta", raw={"command": "unused"}, transport="stdio", command="unused"),
        },
        oauth=False,
        mode="bm25",
    )

    async def fake_connect(spec, store):
        count = MAX_TOOLS_PER_SERVER
        listed = [_tool(f"{spec.name}_{index:04d}") for index in range(count)]
        return object(), listed

    monkeypatch.setattr(runtime, "_connect_and_list", fake_connect)
    monkeypatch.setattr("mcptidy.runtime.MAX_TOTAL_TOOLS", MAX_TOOLS_PER_SERVER + 10)
    try:
        await runtime.start()
        assert len(runtime.tools) == MAX_TOOLS_PER_SERVER + 10
        assert runtime.tool_count("alpha") == MAX_TOOLS_PER_SERVER
        assert runtime.tool_count("beta") == 10
    finally:
        await runtime.aclose()


def test_total_tool_cap_is_above_per_server_cap():
    assert MAX_TOTAL_TOOLS >= MAX_TOOLS_PER_SERVER
    assert MAX_LIST_PAGES >= 1

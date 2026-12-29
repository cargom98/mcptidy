from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from mcp import Client
from tests.helpers import result_is_error, result_text

from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec, parse_server
from mcptidy.runtime import ProxyRuntime, build_mcp_server


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def _tool(server: str, name: str) -> IndexedTool:
    return IndexedTool(
        server=server,
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )


class _ErrorUpstream:
    def __init__(self, *, is_error: bool = True, legacy_is_error: bool = False) -> None:
        self.is_error = is_error
        self.legacy_is_error = legacy_is_error
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> object:
        self.calls.append((name, dict(arguments)))
        block = type("Block", (), {"text": "UPSTREAM FAILURE: bad x"})()
        payload = {
            "content": [block],
            "structured_content": None,
            "is_error": self.is_error,
        }
        if self.legacy_is_error:
            payload["isError"] = True
        return type("Result", (), payload)()


def _runtime(upstream: object, *, require_search: bool = False) -> ProxyRuntime:
    runtime = ProxyRuntime({"billing": _spec("billing")}, require_search=require_search, mode="bm25")
    tool = _tool("billing", "delete_invoice")
    runtime.tools = {tool.qualified_name: tool}
    runtime.engine.build([tool])
    runtime._clients = {"billing": upstream}
    runtime.disabled_tools = {"billing": {"void_invoice"}}
    return runtime


@pytest.mark.asyncio
async def test_upstream_is_error_is_returned_as_call_tool_error():
    runtime = _runtime(_ErrorUpstream(is_error=True))
    result = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert result_is_error(result) is True
    assert "UPSTREAM FAILURE: bad x" in result_text(result)


@pytest.mark.asyncio
async def test_legacy_isError_attribute_is_not_read():
    runtime = _runtime(_ErrorUpstream(is_error=False, legacy_is_error=True))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert result_is_error(result) is False
    assert "UPSTREAM FAILURE: bad x" in result_text(result)
    assert not any("isError" in str(item.message) for item in caught)


@pytest.mark.asyncio
async def test_mcptidy_failures_are_reported_as_errors():
    runtime = _runtime(_ErrorUpstream(is_error=False), require_search=True)
    unknown = await runtime.call_tool("billing/missing_tool", {"id": "x"})
    blocked = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    disabled = await runtime.call_tool("billing/void_invoice", {"id": "inv_1"})
    bad_json = await runtime.call_tool("billing/delete_invoice", "not-json")  # type: ignore[arg-type]
    await runtime.search_tools("delete_invoice", limit=1)
    invalid = await runtime.call_tool("billing/delete_invoice", {})
    runtime._clients = {}
    runtime.errors = {"billing": "connection refused"}
    unavailable = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})

    for result, snippet in (
        (unknown, "Unknown tool"),
        (blocked, "has not been discovered"),
        (disabled, "disabled"),
        (bad_json, "JSON object"),
        (invalid, "missing required argument"),
        (unavailable, "not connected"),
    ):
        assert result_is_error(result) is True
        assert snippet in result_text(result)


@pytest.mark.asyncio
async def test_client_sees_upstream_tool_error(python_cmd):
    script = Path(__file__).resolve().parent / "mock_error_stdio_server.py"
    spec = parse_server("billing", {"command": python_cmd, "args": [str(script)]})
    runtime = ProxyRuntime({"billing": spec}, mode="bm25", oauth=False, require_search=False)
    await runtime.start()
    try:
        async with Client(build_mcp_server(runtime)) as client:
            failed = await client.call_tool(
                "call_tool",
                {"tool_name": "billing/fail_tool", "arguments": {"reason": "bad x"}},
            )
            assert failed.is_error is True
            assert "UPSTREAM FAILURE: bad x" in result_text(failed)
            ok = await client.call_tool(
                "call_tool",
                {"tool_name": "billing/ok_tool", "arguments": {"value": "yes"}},
            )
            assert ok.is_error is False
            assert "ok:yes" in result_text(ok)
            unknown = await client.call_tool(
                "call_tool",
                {"tool_name": "billing/missing", "arguments": {}},
            )
            assert unknown.is_error is True
            assert "Unknown tool" in result_text(unknown)
    finally:
        await runtime.aclose()

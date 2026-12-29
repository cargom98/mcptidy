from __future__ import annotations

from pathlib import Path

import pytest
from mcp import Client
from mcp.types import ImageContent
from tests.helpers import result_is_error, result_text

from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec, parse_server
from mcptidy.runtime import ProxyRuntime, build_mcp_server


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def _tool(name: str) -> IndexedTool:
    return IndexedTool(
        server="billing",
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {}},
    )


class _ContentUpstream:
    def __init__(self, result: object) -> None:
        self.result = result

    async def call_tool(self, name: str, arguments: dict) -> object:
        return self.result


def _runtime(result: object, tool_name: str) -> ProxyRuntime:
    runtime = ProxyRuntime({"billing": _spec("billing")}, mode="bm25", require_search=False)
    tool = _tool(tool_name)
    runtime.tools = {tool.qualified_name: tool}
    runtime.engine.build([tool])
    runtime._clients = {"billing": _ContentUpstream(result)}
    return runtime


@pytest.mark.asyncio
async def test_image_content_is_not_flattened_to_repr():
    image = ImageContent(type="image", data="aGVsbG8=", mimeType="image/png")
    upstream = type("Result", (), {"content": [image], "structured_content": None, "is_error": False})()
    runtime = _runtime(upstream, "show_image")
    result = await runtime.call_tool("billing/show_image", {})
    assert result_is_error(result) is False
    assert len(result.content) == 1
    block = result.content[0]
    assert getattr(block, "type", None) == "image"
    assert getattr(block, "data", None) == "aGVsbG8="
    assert getattr(block, "text", None) in {None, ""}


@pytest.mark.asyncio
async def test_structured_content_keeps_text_blocks():
    text = type("Block", (), {"type": "text", "text": "invoice inv_1 is open"})()
    upstream = type(
        "Result",
        (),
        {
            "content": [text],
            "structured_content": {"invoice_id": "inv_1", "status": "open"},
            "is_error": False,
        },
    )()
    runtime = _runtime(upstream, "structured_text")
    result = await runtime.call_tool("billing/structured_text", {})
    assert result_is_error(result) is False
    assert result_text(result) == "invoice inv_1 is open"
    assert result.structured_content == {"invoice_id": "inv_1", "status": "open"}


@pytest.mark.asyncio
async def test_client_receives_image_and_structured_text(python_cmd):
    script = Path(__file__).resolve().parent / "mock_content_stdio_server.py"
    spec = parse_server("billing", {"command": python_cmd, "args": [str(script)]})
    runtime = ProxyRuntime({"billing": spec}, mode="bm25", oauth=False, require_search=False)
    await runtime.start()
    try:
        async with Client(build_mcp_server(runtime)) as client:
            image = await client.call_tool("call_tool", {"tool_name": "billing/show_image", "arguments": {}})
            assert image.is_error is False
            assert image.content
            block = image.content[0]
            assert getattr(block, "type", None) == "image"
            assert getattr(block, "data", None) == "aGVsbG8="
            structured = await client.call_tool(
                "call_tool",
                {"tool_name": "billing/structured_text", "arguments": {}},
            )
            assert structured.is_error is False
            assert "invoice inv_1 is open" in result_text(structured)
            payload = structured.structured_content
            assert payload is not None
            if isinstance(payload, dict) and "result" in payload and "invoice_id" not in payload:
                payload = payload["result"]
            assert payload["invoice_id"] == "inv_1"
            assert payload["status"] == "open"
    finally:
        await runtime.aclose()

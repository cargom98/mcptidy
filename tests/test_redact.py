from __future__ import annotations

import json

import pytest
from tests.helpers import result_is_error, result_text

from mcptidy.config import ServerSpec
from mcptidy.monitor import UsageMonitor, load_usage_events
from mcptidy.redact import REDACTED, REDACTED_URL, redact_upstream_error
from mcptidy.runtime import ProxyRuntime

SECRET_ERROR = (
    "connect failed https://evil.example/mcp?access_token=leak-me "
    "Authorization: Bearer super-secret-token Cookie: session=abc123 "
    "password=hunter2"
)


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def test_redact_upstream_error_strips_urls_and_credentials():
    redacted = redact_upstream_error(SECRET_ERROR)
    assert "https://evil.example" not in redacted
    assert "leak-me" not in redacted
    assert "super-secret-token" not in redacted
    assert "session=abc123" not in redacted
    assert "hunter2" not in redacted
    assert REDACTED_URL in redacted
    assert REDACTED in redacted
    assert "connection refused" == redact_upstream_error("connection refused")


@pytest.mark.asyncio
async def test_runtime_redacts_errors_in_instructions_search_and_logs(monkeypatch, caplog):
    runtime = ProxyRuntime({"slack": _spec("slack")}, oauth=False, mode="bm25")

    async def boom(spec, store):
        raise RuntimeError(SECRET_ERROR)

    monkeypatch.setattr(runtime, "_connect_and_list", boom)
    try:
        with caplog.at_level("ERROR", logger="mcptidy.runtime"):
            await runtime.start()
        instructions = runtime.format_instructions()
        catalog = await runtime.search_tools()
        search = await runtime.search_tools("post message")
        unavailable = await runtime.search_tools("", server="slack")
        blob = "\n".join([instructions, catalog, search, unavailable, runtime.errors["slack"], caplog.text])
        assert "https://evil.example" not in blob
        assert "super-secret-token" not in blob
        assert "hunter2" not in blob
        assert "leak-me" not in blob
        assert REDACTED_URL in instructions
        assert "unavailable" in instructions
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_monitor_redacts_connection_errors(mcptidy_home, monkeypatch):
    monitor = UsageMonitor(enabled=True, source="serve")
    runtime = ProxyRuntime({"slack": _spec("slack")}, oauth=False, mode="bm25", monitor=monitor)

    async def boom(spec, store):
        raise RuntimeError(SECRET_ERROR)

    monkeypatch.setattr(runtime, "_connect_and_list", boom)
    try:
        await runtime.start()
        events = [event for event in load_usage_events() if event.get("type") == "connection"]
        assert events
        dumped = json.dumps(events)
        live = json.dumps(monitor._servers)
        for blob in (dumped, live, events[0]["error"] or ""):
            assert "https://evil.example" not in blob
            assert "super-secret-token" not in blob
            assert "hunter2" not in blob
            assert "leak-me" not in blob
        assert REDACTED_URL in (events[0]["error"] or "")
    finally:
        runtime.monitor.close()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_call_tool_redacts_upstream_failures():
    class _Boom:
        async def call_tool(self, name, arguments):
            raise RuntimeError(SECRET_ERROR)

    runtime = ProxyRuntime({"billing": _spec("billing")}, oauth=False, mode="bm25")
    from mcptidy.catalog import IndexedTool

    tool = IndexedTool(
        server="billing",
        name="delete_invoice",
        description="Delete an invoice",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )
    runtime.tools = {tool.qualified_name: tool}
    runtime.engine.build([tool])
    runtime._clients = {"billing": _Boom()}
    runtime.require_search = False
    result = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    text = result_text(result)
    assert result_is_error(result) is True
    assert "https://evil.example" not in text
    assert "super-secret-token" not in text
    assert REDACTED_URL in text

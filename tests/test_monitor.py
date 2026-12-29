from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.helpers import result_is_error, result_text

from mcptidy import __version__
from mcptidy.catalog import IndexedTool, classify_access, tool_from_mcp
from mcptidy.cli import main
from mcptidy.config import ServerSpec
from mcptidy.monitor import UsageMonitor, load_usage_events
from mcptidy.paths import usage_dir
from mcptidy.runtime import ProxyRuntime
from mcptidy.wrap import unwrap_config, wrap_config

SECRET_ARG = "super-secret-invoice-token-xyz"
SECRET_RESULT = "deleted:super-secret-invoice-token-xyz"
AUTH_HEADER = "Bearer leaked-oauth-token-abc"


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def _tool(
    server: str,
    name: str,
    description: str,
    *,
    read_only_hint: bool | None = None,
    destructive_hint: bool | None = None,
) -> IndexedTool:
    return IndexedTool(
        server=server,
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        read_only_hint=read_only_hint,
        destructive_hint=destructive_hint,
    )


class _FakeUpstream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> object:
        self.calls.append((name, dict(arguments)))
        block = type("Block", (), {"text": f"deleted:{arguments.get('id', '')}"})()
        return type("Result", (), {"content": [block], "structured_content": None, "is_error": False})()


def _events() -> list[dict]:
    return load_usage_events()


def test_classify_access_uses_annotations_only():
    assert classify_access(True, None) == "read"
    assert classify_access(True, False) == "read"
    assert classify_access(False, None) == "write"
    assert classify_access(None, True) == "write"
    assert classify_access(True, True) == "write"
    assert classify_access(None, None) == "unknown"
    assert classify_access(None, False) == "unknown"


def test_tool_from_mcp_keeps_annotation_hints():
    annotations = type("Ann", (), {"read_only_hint": True, "destructive_hint": False})()
    tool = type(
        "Tool",
        (),
        {
            "name": "list_invoices",
            "description": "List invoices",
            "title": None,
            "input_schema": {"type": "object"},
            "annotations": annotations,
        },
    )()
    indexed = tool_from_mcp("billing", tool)
    assert indexed.read_only_hint is True
    assert indexed.destructive_hint is False
    assert indexed.access == "read"

    bare = type(
        "Tool",
        (),
        {"name": "delete_invoice", "description": "Delete", "title": None, "input_schema": {}, "annotations": None},
    )()
    unknown = tool_from_mcp("billing", bare)
    assert unknown.access == "unknown"


def test_disabled_monitor_writes_nothing(mcptidy_home):
    monitor = UsageMonitor(enabled=False)
    monitor.search(query="secret", server=None, result_count=0, latency_ms=1, kind="query")
    monitor.call(
        tool_name="billing/delete_invoice",
        server="billing",
        tool="delete_invoice",
        outcome="success",
        access="write",
        latency_ms=1,
        result_tokens=3,
        discovered_via_search=False,
    )
    assert not usage_dir().exists() or list(usage_dir().glob("*")) == []


@pytest.mark.asyncio
async def test_runtime_records_search_and_call_without_secrets(mcptidy_home, capsys):
    monitor = UsageMonitor(enabled=True, store_query=True, source="serve", profile="default")
    runtime = ProxyRuntime({"billing": _spec("billing")}, monitor=monitor)
    tools = [
        _tool("billing", "list_invoices", "List invoices", read_only_hint=True),
        _tool("billing", "delete_invoice", "Delete an invoice", destructive_hint=True),
        _tool("billing", "mystery_tool", "No annotations"),
    ]
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    upstream = _FakeUpstream()
    runtime._clients = {"billing": upstream}

    await runtime.search_tools("delete invoice", limit=3)
    result = await runtime.call_tool("billing/delete_invoice", {"id": SECRET_ARG})
    assert SECRET_RESULT in result_text(result)
    assert result_is_error(result) is False
    await runtime.call_tool("billing/list_invoices", {"id": "inv_1"})
    await runtime.call_tool("billing/mystery_tool", {"id": "x"})
    await runtime.call_tool("missing_tool", {"id": "x"})
    await runtime.call_tool("billing/delete_invoice", {})

    captured = capsys.readouterr()
    assert captured.out == ""

    events = _events()
    assert events
    blob = json.dumps(events)
    assert SECRET_ARG not in blob
    assert SECRET_RESULT not in blob
    assert AUTH_HEADER not in blob
    for event in events:
        assert "arguments" not in event
        assert "result" not in event
        assert "headers" not in event
        assert "token" not in event
        assert "access_token" not in event
        assert "refresh_token" not in event

    searches = [event for event in events if event["type"] == "search"]
    assert searches[0]["query"] == "delete invoice"
    assert searches[0]["result_count"] >= 1

    calls = [event for event in events if event["type"] == "call"]
    delete_ok = next(
        event for event in calls if event.get("tool") == "delete_invoice" and event.get("outcome") == "success"
    )
    assert delete_ok["access"] == "write"
    assert delete_ok["discovered_via_search"] is True
    assert delete_ok["result_tokens"] > 0
    listed = next(event for event in calls if event.get("tool") == "list_invoices")
    mystery = next(event for event in calls if event.get("tool") == "mystery_tool")
    assert listed["access"] == "read"
    assert mystery["access"] == "unknown"
    outcomes = {event["outcome"] for event in calls}
    assert "unknown_tool" in outcomes
    assert "invalid_arguments" in outcomes

    usage_files = list(usage_dir().glob("events-*.jsonl"))
    assert usage_files
    if Path("/").exists() and __import__("os").name != "nt":
        assert (usage_files[0].stat().st_mode & 0o777) == 0o600
        assert (usage_dir().stat().st_mode & 0o777) == 0o700


@pytest.mark.asyncio
async def test_require_search_and_unavailable_outcomes(mcptidy_home):
    monitor = UsageMonitor(enabled=True, source="serve")
    runtime = ProxyRuntime(
        {"billing": _spec("billing"), "slack": _spec("slack")},
        require_search=True,
        monitor=monitor,
    )
    tools = [_tool("billing", "delete_invoice", "Delete an invoice", destructive_hint=True)]
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    runtime._clients = {"billing": _FakeUpstream()}
    runtime.errors = {"slack": "connection refused"}
    runtime.tools["slack/post"] = _tool("slack", "post", "Post a message")

    blocked = await runtime.call_tool("billing/delete_invoice", {"id": "inv_1"})
    assert "has not been discovered" in result_text(blocked)
    assert result_is_error(blocked) is True
    await runtime.search_tools(query="", server="slack")
    # slack never connected, so listing it does not discover tools; call stays unavailable
    # after we mark the tool discovered to isolate the unavailable outcome.
    runtime._discovered.add(("slack", "post"))
    unavailable = await runtime.call_tool("slack/post", {"id": "x"})
    assert "not connected" in result_text(unavailable)
    assert result_is_error(unavailable) is True
    outcomes = {event["outcome"] for event in _events() if event["type"] == "call"}
    assert "blocked_require_search" in outcomes
    assert "server_unavailable" in outcomes


@pytest.mark.asyncio
async def test_monitor_no_query_omits_query_text(mcptidy_home):
    monitor = UsageMonitor(enabled=True, store_query=False, source="serve")
    runtime = ProxyRuntime({"billing": _spec("billing")}, monitor=monitor)
    tools = [_tool("billing", "delete_invoice", "Delete an invoice")]
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    runtime._clients = {"billing": _FakeUpstream()}
    await runtime.search_tools("private customer acme", limit=2)
    search = [event for event in _events() if event["type"] == "search"][0]
    assert "query" not in search
    assert search["query_stored"] is False
    assert "private customer acme" not in json.dumps(_events())


@pytest.mark.asyncio
async def test_connection_events_from_runtime_start(mcptidy_home, python_cmd):
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    servers = {
        "alpha": ServerSpec(
            name="alpha",
            raw={"command": python_cmd, "args": [str(script), "--count", "2", "--prefix", "alpha"]},
            transport="stdio",
            command=python_cmd,
            args=[str(script), "--count", "2", "--prefix", "alpha"],
        ),
        "broken": ServerSpec(
            name="broken",
            raw={"command": "mcptidy-definitely-missing-binary-xyz", "args": []},
            transport="stdio",
            command="mcptidy-definitely-missing-binary-xyz",
            args=[],
        ),
    }
    runtime = ProxyRuntime(servers, oauth=False, monitor=UsageMonitor(enabled=True, source="serve"))
    try:
        await runtime.start()
        events = [event for event in _events() if event["type"] == "connection"]
        by_server = {event["server"]: event for event in events if event["outcome"] != "oauth_required"}
        assert by_server["alpha"]["outcome"] == "connected"
        assert by_server["alpha"]["tool_count"] >= 2
        assert by_server["alpha"]["duration_ms"] >= 0
        assert by_server["broken"]["outcome"] == "failed"
        live = list((usage_dir() / "live").glob("*.json"))
        assert live
        payload = json.loads(live[0].read_text(encoding="utf-8"))
        assert payload["servers"]["alpha"]["status"] == "connected"
        assert payload["servers"]["broken"]["status"] == "unavailable"
    finally:
        runtime.monitor.close()
        await runtime.aclose()


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


@pytest.mark.asyncio
async def test_wrap_monitor_persists_and_unwraps(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {"noisy": _stdio_server(python_cmd, 4, "noisy")}
    config.write_text(json.dumps({"mcpServers": original}, indent=2) + "\n", encoding="utf-8")
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="mon",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 6},
        monitor=True,
        monitor_no_query=True,
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"] == [
        f"mcptidy=={__version__}",
        "serve",
        "--profile",
        "mon",
        "--mode",
        "hybrid",
        "--require-search",
        "--monitor",
        "--monitor-no-query",
    ]
    unwrap_config(config_path=str(config), client=None, profile="mon")
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]
    assert restored["mcpServers"]["noisy"]["args"] == original["noisy"]["args"]
    assert "--monitor" not in json.dumps(restored)


def test_cli_wrap_monitor_flag(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"noisy": _stdio_server(python_cmd, 4, "noisy")}}, indent=2) + "\n",
        encoding="utf-8",
    )

    async def _counts(_config):
        return {"noisy": 6}

    monkeypatch.setattr("mcptidy.wrap.count_tools_for_wrap", _counts)
    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--monitor", "--profile", "cli-mon"])
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert "--monitor" in wrapped["mcpServers"]["mcptidy"]["args"]
    unwrap_code = main(["unwrap", "--config", str(config), "--profile", "cli-mon"])
    assert unwrap_code == 0
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]


def test_serve_and_proxy_pass_monitor(monkeypatch):
    seen: list[tuple[bool, bool]] = []

    async def fake_run(runtime: ProxyRuntime) -> None:
        seen.append((runtime.monitor.enabled, runtime.monitor.store_query))

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    monkeypatch.setattr("mcptidy.runtime.servers_from_profile", lambda profile: {})
    monkeypatch.setattr(
        "mcptidy.runtime.selection_from_profile",
        lambda profile: type("Selection", (), {"enabled_tools": None, "disabled_tools": {}})(),
    )
    assert main(["serve", "--profile", "default", "--monitor"]) == 0
    assert main(["serve", "--profile", "default", "--monitor-no-query"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth", "--monitor"]) == 0
    assert main(["serve", "--profile", "default"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth"]) == 0
    assert main(["serve", "--profile", "default", "--no-monitor"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth", "--no-monitor"]) == 0
    assert main(["serve", "--profile", "default", "--no-monitor", "--monitor-no-query"]) == 0
    assert seen == [
        (True, True),
        (True, False),
        (True, True),
        (True, True),
        (True, True),
        (False, True),
        (False, True),
        (True, False),
    ]

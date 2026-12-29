from __future__ import annotations

import json
import socket
import sys
import time
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from mcptidy.wrap import wrap_config


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


def _mcptidy_stdio(*args: str, extra_env: dict[str, str] | None = None) -> StdioServerParameters:
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    if extra_env:
        env.update(extra_env)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcptidy", *args],
        env=env,
    )


@pytest.mark.asyncio
async def test_serve_exposes_two_tools_and_dispatches(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": _stdio_server(python_cmd, 12, "alpha"),
                    "beta": _stdio_server(python_cmd, 12, "beta"),
                }
            }
        ),
        encoding="utf-8",
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="e2e",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"alpha": 14, "beta": 14},
    )
    params = _mcptidy_stdio("serve", "--profile", "e2e", extra_env={"MCPTIDY_HOME": str(mcptidy_home)})
    async with Client(params, read_timeout_seconds=30) as client:
        listed = await client.list_tools()
        names = sorted(tool.name for tool in listed.tools)
        assert names == ["call_tool", "search_tools"]
        assert client.instructions
        assert "alpha" in client.instructions
        assert "beta" in client.instructions
        assert "Search-first mode is required" in client.instructions
        blocked = await client.call_tool(
            "call_tool",
            {"tool_name": "alpha/alpha_delete_invoice", "arguments": {"invoice_id": "inv_1"}},
        )
        assert blocked.is_error is True
        assert "has not been discovered" in _result_text(blocked)
        catalog = await client.call_tool("search_tools", {})
        catalog_text = _result_text(catalog)
        assert "alpha" in catalog_text
        assert "beta" in catalog_text
        assert "connected" in catalog_text
        search = await client.call_tool("search_tools", {"query": "delete invoice", "limit": 5})
        text = _result_text(search)
        assert "delete_invoice" in text
        assert "inputSchema" not in text
        called = await client.call_tool(
            "call_tool",
            {"tool_name": "alpha/alpha_delete_invoice", "arguments": {"invoice_id": "inv_1"}},
        )
        assert called.is_error is False
        assert "deleted:inv_1" in _result_text(called)
        bad = await client.call_tool(
            "call_tool",
            {"tool_name": "alpha/alpha_delete_invoice", "arguments": {}},
        )
        assert bad.is_error is True
        assert "missing required argument" in _result_text(bad)


@pytest.mark.asyncio
async def test_serve_instructions_and_empty_search_include_unavailable_server(
    tmp_path, mcptidy_home, python_cmd
):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": _stdio_server(python_cmd, 4, "alpha"),
                    "broken": {"command": "mcptidy-definitely-missing-binary-xyz", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="discover",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"alpha": 6, "broken": 20},
    )
    params = _mcptidy_stdio("serve", "--profile", "discover", extra_env={"MCPTIDY_HOME": str(mcptidy_home)})
    async with Client(params, read_timeout_seconds=30) as client:
        listed = await client.list_tools()
        names = sorted(tool.name for tool in listed.tools)
        assert names == ["call_tool", "search_tools"]
        instructions = client.instructions or ""
        assert "alpha" in instructions
        assert "connected" in instructions
        assert "broken" in instructions
        assert "unavailable" in instructions
        catalog = _result_text(await client.call_tool("search_tools", {"query": "  "}))
        assert "alpha" in catalog
        assert "connected" in catalog
        assert "broken" in catalog
        assert "unavailable" in catalog
        listed_alpha = _result_text(
            await client.call_tool("search_tools", {"query": "", "server": "alpha", "limit": 3})
        )
        assert "alpha/" in listed_alpha
        missing = _result_text(await client.call_tool("search_tools", {"query": "", "server": "nope"}))
        assert "Unknown server" in missing
        assert "alpha" in missing


@pytest.mark.asyncio
async def test_proxy_http_mock_server(python_cmd):
    import subprocess

    port = _free_port()
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    proc = subprocess.Popen(
        [python_cmd, str(script), "--count", "10", "--prefix", "remote", "--http", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_port(port)
        params = _mcptidy_stdio("proxy", f"http://127.0.0.1:{port}/mcp", "--no-oauth", "--name", "remote")
        async with Client(params, read_timeout_seconds=30) as client:
            listed = await client.list_tools()
            names = sorted(tool.name for tool in listed.tools)
            assert names == ["call_tool", "search_tools"]
            search = await client.call_tool("search_tools", {"query": "getUserProfile", "limit": 3})
            assert "getUserProfile" in _result_text(search)
            called = await client.call_tool(
                "call_tool",
                {"tool_name": "remote/remote_getUserProfile", "arguments": {"user_id": "u42"}},
            )
            assert "profile:u42" in _result_text(called)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _wait_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            try:
                sock.connect(("127.0.0.1", port))
                return
            except OSError:
                time.sleep(0.1)
    raise RuntimeError(f"server on port {port} did not start")


def _result_text(result) -> str:
    content = getattr(result, "content", None) or []
    parts = []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return json.dumps(structured)
    return str(result)

from __future__ import annotations

from pathlib import Path

import pytest
from tests.helpers import result_is_error, result_text

from mcptidy.cli import main
from mcptidy.config import parse_server
from mcptidy.runtime import ProxyRuntime


def _slow_spec(python_cmd: str, delay: float):
    script = Path(__file__).resolve().parent / "mock_slow_stdio_server.py"
    return parse_server("billing", {"command": python_cmd, "args": [str(script), "--delay", str(delay)]})


@pytest.mark.asyncio
async def test_tool_call_can_exceed_connect_timeout(python_cmd):
    runtime = ProxyRuntime(
        {"billing": _slow_spec(python_cmd, 6.5)},
        mode="bm25",
        oauth=False,
        require_search=False,
        connect_timeout=5.0,
    )
    await runtime.start()
    try:
        assert "billing" not in runtime.errors
        result = await runtime.call_tool("billing/slow_tool", {"label": "late"})
        assert result_is_error(result) is False
        assert "slow:late" in result_text(result)
        again = await runtime.call_tool("billing/fast_tool", {})
        assert "fast:ok" in result_text(again)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_call_timeout_still_limits_slow_tools(python_cmd):
    runtime = ProxyRuntime(
        {"billing": _slow_spec(python_cmd, 2.0)},
        mode="bm25",
        oauth=False,
        require_search=False,
        connect_timeout=5.0,
        call_timeout=0.4,
    )
    await runtime.start()
    try:
        result = await runtime.call_tool("billing/slow_tool", {"label": "late"})
        assert result_is_error(result) is True
        assert "timed out" in result_text(result).lower() or "Upstream call failed" in result_text(result)
        again = await runtime.call_tool("billing/fast_tool", {})
        assert result_is_error(again) is False
        assert "fast:ok" in result_text(again)
    finally:
        await runtime.aclose()


def test_serve_and_proxy_pass_call_timeout(monkeypatch):
    seen: list[float | None] = []

    async def fake_run(runtime: ProxyRuntime) -> None:
        seen.append(runtime.call_timeout)

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    monkeypatch.setattr("mcptidy.runtime.servers_from_profile", lambda profile: {})
    monkeypatch.setattr(
        "mcptidy.runtime.selection_from_profile",
        lambda profile: type("Selection", (), {"enabled_tools": None, "disabled_tools": {}})(),
    )
    assert main(["serve", "--profile", "default"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth"]) == 0
    assert main(["serve", "--profile", "default", "--call-timeout", "12.5"]) == 0
    assert main(["proxy", "https://example.com/mcp", "--no-oauth", "--call-timeout", "8"]) == 0
    assert seen == [None, None, 12.5, 8.0]


def test_call_timeout_must_be_positive(monkeypatch):
    async def fake_run(runtime: ProxyRuntime) -> None:
        return None

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    monkeypatch.setattr("mcptidy.runtime.servers_from_profile", lambda profile: {})
    monkeypatch.setattr(
        "mcptidy.runtime.selection_from_profile",
        lambda profile: type("Selection", (), {"enabled_tools": None, "disabled_tools": {}})(),
    )
    assert main(["serve", "--profile", "default", "--call-timeout", "0"]) == 1

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from tests.helpers import result_is_error, result_text

from mcptidy.config import load_config, parse_server
from mcptidy.runtime import ProxyRuntime
from mcptidy.setup import SetupSession


def _changing_spec(python_cmd: str, state_file: Path | None = None):
    script = Path(__file__).resolve().parent / "mock_changing_stdio_server.py"
    args = [str(script)]
    if state_file is not None:
        args.extend(["--state-file", str(state_file)])
    raw = {"command": python_cmd, "args": args}
    return parse_server("billing", raw)


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not met before timeout")


@pytest.mark.asyncio
async def test_connect_tool_refreshes_real_tools_in_same_session(python_cmd):
    runtime = ProxyRuntime({"billing": _changing_spec(python_cmd)}, mode="bm25", oauth=False)
    await runtime.start()
    try:
        listed = await runtime.search_tools("", server="billing", limit=10)
        assert "billing/connect_account" in listed
        assert "billing_delete_invoice" not in listed
        connected = await runtime.call_tool("billing/connect_account", {})
        assert "connected" in result_text(connected)
        await _wait_for(lambda: "billing/billing_delete_invoice" in runtime.tools)
        refreshed = await runtime.search_tools("delete invoice", limit=5)
        assert "billing/billing_delete_invoice" in refreshed
        called = await runtime.call_tool("billing/billing_delete_invoice", {"invoice_id": "inv_1"})
        assert "deleted:inv_1" in result_text(called)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_refresh_keeps_new_tools_disabled_until_enabled(python_cmd):
    runtime = ProxyRuntime(
        {"billing": _changing_spec(python_cmd)},
        mode="bm25",
        oauth=False,
        enabled_tools={"billing": {"connect_account"}},
        disabled_tools={"billing": set()},
    )
    await runtime.start()
    try:
        listed = await runtime.search_tools("", server="billing", limit=10)
        assert "billing/connect_account" in listed
        connected = await runtime.call_tool("billing/connect_account", {})
        assert "connected" in result_text(connected)
        await _wait_for(lambda: "billing_delete_invoice" in runtime.disabled_tools.get("billing", set()))
        search = await runtime.search_tools("delete invoice", limit=10)
        assert "billing_delete_invoice" not in search
        catalog = await runtime.search_tools("", server="billing", limit=10)
        assert "billing_delete_invoice" not in catalog
        refused = await runtime.call_tool("billing/billing_delete_invoice", {"invoice_id": "inv_2"})
        assert "disabled" in result_text(refused).lower()
        assert result_is_error(refused) is True
        still = await runtime.call_tool("billing/connect_account", {})
        assert "connected" in result_text(still)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_setup_reconnect_lists_new_tools_disabled_after_selection(
    tmp_path, python_cmd, memory_keyring
):
    state = tmp_path / "connected.flag"
    config = tmp_path / "mcp.json"
    script = Path(__file__).resolve().parent / "mock_changing_stdio_server.py"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "billing": {
                        "command": python_cmd,
                        "args": [str(script), "--state-file", str(state)],
                    }
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = SetupSession(load_config(config), profile="refresh-setup", open_browser=False)
    first = await session.connect_server("billing")
    names = [item["name"] for item in first["tools"]]
    assert names == ["connect_account"]
    session.save_selection(["billing"], {"billing": ["connect_account"]})
    state.write_text("connected\n", encoding="utf-8")
    second = await session.connect_server("billing")
    by_name = {item["name"]: item["enabled"] for item in second["tools"]}
    assert by_name["connect_account"] is True
    assert by_name["billing_delete_invoice"] is False
    assert by_name["crm_getUserProfile"] is False


class MemoryKeyring:
    priority = 1.0

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._data.pop((service, username), None)


@pytest.fixture
def memory_keyring(monkeypatch):
    backend = MemoryKeyring()
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    monkeypatch.setattr("keyring.get_password", backend.get_password)
    monkeypatch.setattr("keyring.set_password", backend.set_password)
    monkeypatch.setattr("keyring.delete_password", backend.delete_password)
    return backend

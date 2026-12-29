from __future__ import annotations

import pytest
from tests.helpers import result_is_error, result_text

from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec
from mcptidy.runtime import ProxyRuntime


def _spec(name: str) -> ServerSpec:
    return ServerSpec(name=name, raw={"command": "unused"}, transport="stdio", command="unused")


def _tool(server: str, name: str) -> IndexedTool:
    return IndexedTool(
        server=server,
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )


class _FakeUpstream:
    def __init__(self, label: str) -> None:
        self.label = label
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> object:
        self.calls.append((name, dict(arguments)))
        block = type("Block", (), {"text": f"{self.label}:{name}:{arguments.get('id', '')}"})()
        return type("Result", (), {"content": [block], "structured_content": None, "is_error": False})()


def _runtime(*, alpha_enabled: bool, beta_enabled: bool) -> tuple[ProxyRuntime, _FakeUpstream, _FakeUpstream]:
    alpha = _FakeUpstream("alpha")
    beta = _FakeUpstream("beta")
    runtime = ProxyRuntime(
        {"alpha": _spec("alpha"), "beta": _spec("beta")},
        mode="bm25",
        require_search=False,
    )
    tools = []
    disabled: dict[str, set[str]] = {"alpha": set(), "beta": set()}
    if alpha_enabled:
        tools.append(_tool("alpha", "same_delete_invoice"))
    else:
        disabled["alpha"].add("same_delete_invoice")
    if beta_enabled:
        tools.append(_tool("beta", "same_delete_invoice"))
    else:
        disabled["beta"].add("same_delete_invoice")
    runtime.tools = {tool.qualified_name: tool for tool in tools}
    runtime.engine.build(tools)
    runtime._clients = {"alpha": alpha, "beta": beta}
    runtime.disabled_tools = disabled
    return runtime, alpha, beta


@pytest.mark.asyncio
async def test_bare_name_uses_enabled_copy_when_another_server_disabled_it():
    runtime, alpha, beta = _runtime(alpha_enabled=True, beta_enabled=False)
    result = await runtime.call_tool("same_delete_invoice", {"id": "inv_1"})
    assert result_is_error(result) is False
    assert result_text(result) == "alpha:same_delete_invoice:inv_1"
    assert alpha.calls == [("same_delete_invoice", {"id": "inv_1"})]
    assert beta.calls == []


@pytest.mark.asyncio
async def test_qualified_disabled_name_is_still_refused():
    runtime, alpha, beta = _runtime(alpha_enabled=True, beta_enabled=False)
    refused = await runtime.call_tool("beta/same_delete_invoice", {"id": "inv_1"})
    assert result_is_error(refused) is True
    assert "beta/same_delete_invoice is disabled" in result_text(refused)
    allowed = await runtime.call_tool("alpha/same_delete_invoice", {"id": "inv_2"})
    assert result_text(allowed) == "alpha:same_delete_invoice:inv_2"
    assert beta.calls == []
    assert alpha.calls == [("same_delete_invoice", {"id": "inv_2"})]


@pytest.mark.asyncio
async def test_ambiguous_bare_name_lists_qualified_options():
    runtime, alpha, beta = _runtime(alpha_enabled=True, beta_enabled=True)
    result = await runtime.call_tool("same_delete_invoice", {"id": "inv_1"})
    text = result_text(result)
    assert result_is_error(result) is True
    assert "ambiguous" in text.lower()
    assert "alpha/same_delete_invoice" in text
    assert "beta/same_delete_invoice" in text
    assert "Unknown tool" not in text
    assert alpha.calls == []
    assert beta.calls == []
    chosen = await runtime.call_tool("beta/same_delete_invoice", {"id": "inv_3"})
    assert result_text(chosen) == "beta:same_delete_invoice:inv_3"


@pytest.mark.asyncio
async def test_bare_name_is_disabled_only_when_every_copy_is_disabled():
    runtime, alpha, beta = _runtime(alpha_enabled=False, beta_enabled=False)
    result = await runtime.call_tool("same_delete_invoice", {"id": "inv_1"})
    text = result_text(result)
    assert result_is_error(result) is True
    assert "disabled" in text.lower()
    assert "alpha/same_delete_invoice" in text
    assert "beta/same_delete_invoice" in text
    assert alpha.calls == []
    assert beta.calls == []


@pytest.mark.asyncio
async def test_require_search_still_gates_a_unique_bare_name():
    runtime, alpha, _beta = _runtime(alpha_enabled=True, beta_enabled=False)
    runtime.require_search = True
    blocked = await runtime.call_tool("same_delete_invoice", {"id": "inv_1"})
    assert result_is_error(blocked) is True
    assert "has not been discovered" in result_text(blocked)
    assert alpha.calls == []
    await runtime.search_tools("same_delete_invoice", limit=5)
    allowed = await runtime.call_tool("same_delete_invoice", {"id": "inv_1"})
    assert result_is_error(allowed) is False
    assert result_text(allowed) == "alpha:same_delete_invoice:inv_1"

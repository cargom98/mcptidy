"""Long-lived stdio MCP runtime that exposes only search_tools and call_tool."""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import Any

from mcp.server.mcpserver import MCPServer

from mcptidy.auth_detect import http_auth_challenge
from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec, parse_server
from mcptidy.log import get_logger
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.search import SearchEngine, format_search_results
from mcptidy.upstream import connect_spec, list_all_tools
from mcptidy.validate import format_schema_hint, validate_arguments
from mcptidy.wrap import load_profile

log = get_logger("mcptidy.runtime")

_ERROR_SNIPPET = 80
_SEARCH_LIMIT_MAX = 25


def _load_embedder(mode: str):
    if mode != "hybrid":
        return None
    try:
        from mcptidy.embeddings import default_embedder

        return default_embedder()
    except Exception as exc:
        log.warning("hybrid mode requested but embeddings extra is unavailable (%s); using bm25", exc)
        return None


class ProxyRuntime:
    def __init__(
        self,
        servers: dict[str, ServerSpec],
        *,
        mode: str = "bm25",
        oauth: bool = True,
        client_id: str | None = None,
        redirect_port: int | None = None,
        open_browser: bool = True,
        target_name: str | None = None,
        require_search: bool = False,
    ) -> None:
        self.servers = servers
        self.mode = mode if mode in {"bm25", "hybrid"} else "bm25"
        self.oauth = oauth
        self.client_id = client_id
        self.redirect_port = redirect_port
        self.open_browser = open_browser
        self.target_name = target_name
        self.require_search = require_search
        self.engine = SearchEngine(mode=self.mode, embedder=_load_embedder(self.mode))
        self.tools: dict[str, IndexedTool] = {}
        self._clients: dict[str, Any] = {}
        self._stack = AsyncExitStack()
        self.errors: dict[str, str] = {}
        # Canonical (server, tool) pairs returned by search_tools in this process,
        # which is one MCP session for the stdio proxy.
        self._discovered: set[tuple[str, str]] = set()

    async def start(self) -> None:
        store = None
        needs_oauth = self.oauth and any(spec.is_http and not spec.headers for spec in self.servers.values())
        if needs_oauth:
            try:
                from mcptidy.keychain import assert_secure_keyring

                assert_secure_keyring()
                store = KeyringOAuthStore()
            except Exception as exc:
                # HTTP servers with static bearer headers can still run; OAuth servers fail closed later.
                log.warning("keychain not ready for OAuth (%s)", exc)
                store = None
        indexed: list[IndexedTool] = []
        for name, spec in self.servers.items():
            try:
                client, listed = await self._connect_and_list(spec, store)
                self._clients[name] = client
                from mcptidy.catalog import tool_from_mcp

                for tool in listed:
                    item = tool_from_mcp(name, tool)
                    indexed.append(item)
                    self.tools[item.qualified_name] = item
                    # Also allow unqualified names when unique; resolved at call time.
                if store is not None and spec.url:
                    store.remember_target(self.target_name or name, spec.url)
                log.info("indexed %s tools from %s", len(listed), name)
            except Exception as exc:
                self.errors[name] = str(exc)
                log.error("failed to connect %s: %s", name, exc)
        self.engine.build(indexed)
        if self.mode == "hybrid":
            await self.engine.ensure_vectors()

    async def _connect_and_list(self, spec: ServerSpec, store: KeyringOAuthStore | None):
        """Connect, listing tools. HTTP servers are tried without OAuth first."""

        async def _open(oauth: bool):
            client = await self._stack.enter_async_context(
                connect_spec(
                    spec,
                    oauth=oauth,
                    client_id=self.client_id,
                    redirect_port=self.redirect_port,
                    store=store,
                    open_browser=self.open_browser,
                )
            )
            listed = await list_all_tools(client)
            return client, listed

        if spec.transport == "stdio" or spec.headers or not spec.is_http:
            return await _open(False)
        try:
            return await _open(False)
        except Exception as first:
            if not self.oauth:
                raise
            needs_auth = await http_auth_challenge(first, spec.url, headers=spec.headers or None)
            if not needs_auth:
                raise
            if store is None:
                raise RuntimeError("OS keychain is required for OAuth MCP servers") from first
            log.info("%s requires OAuth; starting browser login", spec.name)
            return await _open(True)

    async def aclose(self) -> None:
        await self._stack.aclose()

    def resolve_tool(self, tool_name: str) -> IndexedTool | None:
        if tool_name in self.tools:
            return self.tools[tool_name]
        matches = [tool for tool in self.tools.values() if tool.name == tool_name]
        if len(matches) == 1:
            return matches[0]
        return None

    def tool_count(self, server: str) -> int:
        return sum(1 for tool in self.tools.values() if tool.server == server)

    def server_status_label(self, name: str) -> str:
        count = self.tool_count(name)
        noun = "tool" if count == 1 else "tools"
        if name in self.errors:
            return f"{name} ({count} {noun}, unavailable: {_short_error(self.errors[name])})"
        if name in self._clients:
            return f"{name} ({count} {noun}, connected)"
        return f"{name} ({count} {noun}, unavailable)"

    def format_instructions(self) -> str:
        parts = ["Search tools with search_tools, then invoke them with call_tool."]
        if self.servers:
            catalog = "; ".join(self.server_status_label(name) for name in self.servers)
            parts.append(f"Wrapped servers: {catalog}.")
        parts.append(
            'Call search_tools with an empty query to list wrapped servers, or pass server="<name>" to filter.'
        )
        if self.require_search:
            parts.append(
                "Search-first mode is required. call_tool rejects any tool this session has not seen "
                "in search_tools results. An empty search lists servers and does not authorize a call. "
                "Pass a keyword query or a server name, then use the exact tool name and input schema "
                "from that result."
            )
        return " ".join(parts)

    def format_server_catalog(self) -> str:
        if not self.servers:
            return "No wrapped servers are configured."
        lines = ["Wrapped servers:"]
        for name in self.servers:
            lines.append(f"- {self.server_status_label(name)}")
        lines.append('Filter with server="<name>" or search with keywords.')
        return "\n".join(lines)

    def _normalize_limit(self, limit: int) -> int:
        return max(1, min(int(limit), _SEARCH_LIMIT_MAX))

    def _list_server_tools(self, server: str, limit: int) -> str:
        if server not in self.servers:
            known = ", ".join(self.servers) or "(none)"
            return f"Unknown server {server!r}. Wrapped servers: {known}."
        if server in self.errors:
            return f"Server {server!r} is unavailable: {self.errors[server]}"
        tools = sorted((tool for tool in self.tools.values() if tool.server == server), key=lambda tool: tool.name)
        if not tools:
            return f"{server} is connected with 0 tools."
        shown = tools[: self._normalize_limit(limit)]
        self._mark_discovered(shown)
        text = format_search_results(shown)
        remaining = len(tools) - len(shown)
        if remaining:
            text += (
                f"\n\nShowing {len(shown)} of {len(tools)} tools on {server}. "
                "Search with keywords to narrow results."
            )
        return text

    async def search_tools(self, query: str = "", limit: int = 5, server: str | None = None) -> str:
        query = "" if query is None else str(query)
        server_name = None if server is None else str(server).strip() or None
        if not query.strip():
            if server_name is None:
                return self.format_server_catalog()
            return self._list_server_tools(server_name, limit)
        matches = await self.engine.search(query, limit=limit, server=server_name)
        self._mark_discovered(matches)
        text = format_search_results(matches)
        if self.errors:
            failed = ", ".join(f"{name} ({err})" for name, err in self.errors.items())
            text += f"\n\nUnavailable servers: {failed}"
        return text

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                return "arguments must be a JSON object, not a raw string"
        tool = self.resolve_tool(tool_name)
        if tool is None:
            if self.require_search:
                return (
                    f"Unknown tool {tool_name!r}. "
                    "Run search_tools with a keyword query or a server name to inspect the exact "
                    "tool name and input schema before calling call_tool."
                )
            suggestions = await self.engine.search(tool_name, limit=5)
            hint = format_search_results(suggestions)
            return f"Unknown tool {tool_name!r}. Closest matches:\n{hint}"
        if self.require_search and (tool.server, tool.name) not in self._discovered:
            return _undiscovered_tool_message(tool)
        errors = validate_arguments(tool.input_schema, arguments)
        if errors:
            return format_schema_hint(tool.qualified_name, tool.input_schema, errors)
        client = self._clients.get(tool.server)
        if client is None:
            return f"Upstream server {tool.server!r} is not connected: {self.errors.get(tool.server, 'unknown error')}"
        try:
            result = await client.call_tool(tool.name, arguments or {})
        except Exception as exc:
            return f"Upstream call failed for {tool.qualified_name}: {exc}"
        return _render_call_result(result)

    def _mark_discovered(self, tools: list[IndexedTool]) -> None:
        for tool in tools:
            self._discovered.add((tool.server, tool.name))


def _undiscovered_tool_message(tool: IndexedTool) -> str:
    return (
        f"Tool {tool.qualified_name!r} has not been discovered in this session. "
        "Run search_tools first with a keyword query or a server name to inspect the exact "
        "tool name and input schema before calling call_tool. "
        f"For example: search_tools(query={tool.name!r}) or search_tools(server={tool.server!r}). "
        "An empty search_tools() only lists wrapped servers and does not authorize a call."
    )


def _render_call_result(result: Any) -> str:
    if hasattr(result, "structured_content") and result.structured_content is not None:
        try:
            return json.dumps(result.structured_content, ensure_ascii=False)
        except TypeError:
            pass
    content = getattr(result, "content", None)
    if content:
        parts: list[str] = []
        for block in content:
            text = getattr(block, "text", None)
            if text is not None:
                parts.append(text)
            else:
                parts.append(str(block))
        if parts:
            return "\n".join(parts)
    if hasattr(result, "model_dump"):
        return json.dumps(result.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
    return str(result)


def servers_from_profile(profile: str) -> dict[str, ServerSpec]:
    payload = load_profile(profile)
    wrapped = payload.get("wrapped_servers") or {}
    if not isinstance(wrapped, dict) or not wrapped:
        raise RuntimeError(f"Profile {profile!r} has no wrapped servers")
    return {name: parse_server(name, raw) for name, raw in wrapped.items()}


def _short_error(message: str, limit: int = _ERROR_SNIPPET) -> str:
    text = " ".join(str(message).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_mcp_server(runtime: ProxyRuntime) -> MCPServer:
    mcp = MCPServer("mcptidy", instructions=runtime.format_instructions())

    @mcp.tool(name="search_tools")
    async def search_tools(query: str = "", limit: int = 5, server: str | None = None) -> str:
        """Search wrapped MCP tools. An empty query lists wrapped servers."""
        return await runtime.search_tools(query, limit=limit, server=server)

    @mcp.tool(name="call_tool")
    async def call_tool(tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        """Call a wrapped MCP tool by name with a flat arguments object."""
        return await runtime.call_tool(tool_name, arguments)

    return mcp


async def run_stdio(runtime: ProxyRuntime) -> None:
    await runtime.start()
    mcp = build_mcp_server(runtime)
    try:
        await mcp.run_stdio_async()
    finally:
        await runtime.aclose()

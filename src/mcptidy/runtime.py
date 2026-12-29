"""Long-lived stdio MCP runtime that exposes only search_tools and call_tool."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)

from mcptidy.auth_detect import http_auth_challenge
from mcptidy.catalog import IndexedTool
from mcptidy.config import ServerSpec, parse_server
from mcptidy.keychain import KeychainUnavailable
from mcptidy.limits import MAX_TOTAL_TOOLS
from mcptidy.log import get_logger
from mcptidy.monitor import DISABLED_MONITOR, UsageMonitor, elapsed_ms, result_token_count
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.redact import redact_upstream_error
from mcptidy.search import SearchEngine, format_search_results
from mcptidy.secrets import SecretRefError, is_keychain_ref, resolve_server_secrets
from mcptidy.upstream import DEFAULT_CALL_TIMEOUT, DEFAULT_TIMEOUT, connect_spec, header_bearer, list_all_tools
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
        log.warning("hybrid search unavailable (%s); falling back to BM25", exc)
        return None


class ProxyRuntime:
    def __init__(
        self,
        servers: dict[str, ServerSpec],
        *,
        mode: str = "hybrid",
        oauth: bool = True,
        client_id: str | None = None,
        redirect_port: int | None = None,
        open_browser: bool = True,
        target_name: str | None = None,
        require_search: bool = False,
        monitor: UsageMonitor | None = None,
        enabled_tools: dict[str, set[str]] | None = None,
        disabled_tools: dict[str, set[str]] | None = None,
        connect_timeout: float = DEFAULT_TIMEOUT,
        call_timeout: float | None = DEFAULT_CALL_TIMEOUT,
    ) -> None:
        self.servers = servers
        self.mode = mode if mode in {"bm25", "hybrid"} else "hybrid"
        self.oauth = oauth
        self.client_id = client_id
        self.redirect_port = redirect_port
        self.open_browser = open_browser
        self.target_name = target_name
        self.require_search = require_search
        self.monitor = monitor if monitor is not None else DISABLED_MONITOR
        self.enabled_tools = enabled_tools
        self.disabled_tools = disabled_tools or {}
        self.connect_timeout = float(connect_timeout)
        self.call_timeout = None if call_timeout is None else float(call_timeout)
        embedder = _load_embedder(self.mode)
        if self.mode == "hybrid" and embedder is None:
            self.mode = "bm25"
        self.engine = SearchEngine(mode=self.mode, embedder=embedder)
        self.tools: dict[str, IndexedTool] = {}
        self._clients: dict[str, Any] = {}
        self._stack = AsyncExitStack()
        self.errors: dict[str, str] = {}
        # Canonical (server, tool) pairs returned by search_tools in this process,
        # which is one MCP session for the stdio proxy.
        self._discovered: set[tuple[str, str]] = set()
        self._catalog_lock = asyncio.Lock()
        self._refreshing: set[str] = set()
        self._refresh_pending: set[str] = set()
        self._watch_tasks: list[asyncio.Task[None]] = []
        self._catalog_ready = False
        self._oauth_store: KeyringOAuthStore | None = None

    async def start(self) -> None:
        store = None
        needs_oauth = self.oauth and any(
            spec.is_http and not _static_http_credentials(spec) for spec in self.servers.values()
        )
        if needs_oauth:
            try:
                from mcptidy.keychain import assert_secure_keyring

                assert_secure_keyring()
                store = KeyringOAuthStore()
            except Exception as exc:
                # HTTP servers with static bearer headers can still run; OAuth servers fail closed later.
                log.warning("keychain not ready for OAuth (%s)", exc)
                store = None
        self._oauth_store = store
        self.monitor.configure_runtime(require_search=self.require_search, servers=list(self.servers))
        for name, spec in self.servers.items():
            started = time.perf_counter()
            try:
                spec = self._spec_for_connect(spec)
                client, listed = await self._connect_and_list(spec, store)
                self._clients[name] = client
                accepted = self._replace_server_tools(name, listed)
                if store is not None and spec.url:
                    store.remember_target(self.target_name or name, spec.url)
                log.info("indexed %s tools from %s", accepted, name)
                self.monitor.connection(name, "connected", elapsed_ms(started), accepted)
                self._start_tool_watch(name, client)
            except (SecretRefError, KeychainUnavailable) as exc:
                message = str(exc)
                self.errors[name] = message
                log.error("failed to connect %s: %s", name, message)
                self.monitor.connection(
                    name, "failed", elapsed_ms(started), 0, error=_short_error(message, limit=160)
                )
            except Exception as exc:
                message = redact_upstream_error(str(exc))
                self.errors[name] = message
                log.error("failed to connect %s: %s", name, message)
                self.monitor.connection(
                    name, "failed", elapsed_ms(started), 0, error=_short_error(message, limit=160)
                )
        await self._rebuild_search_index()
        self._catalog_ready = True
        self.monitor.write_live()

    def _spec_for_connect(self, spec: ServerSpec) -> ServerSpec:
        raw = dict(spec.raw)
        if spec.auth and "auth" not in raw:
            raw["auth"] = spec.auth
        if spec.env and "env" not in raw:
            raw["env"] = dict(spec.env)
        if spec.headers and "headers" not in raw:
            raw["headers"] = dict(spec.headers)
        return parse_server(spec.name, resolve_server_secrets(raw))

    async def _connect_and_list(self, spec: ServerSpec, store: KeyringOAuthStore | None):
        """Connect, listing tools. HTTP servers are tried without OAuth first."""

        async def _open(oauth: bool):
            # asyncio.wait_for() runs the awaitable in a new task. MCP Client cancel
            # scopes cannot exit from a different task, which breaks Python 3.11.
            async with asyncio.timeout(self.connect_timeout):
                client = await self._stack.enter_async_context(
                    connect_spec(
                        spec,
                        timeout=self.connect_timeout,
                        session_read_timeout=self.call_timeout,
                        oauth=oauth,
                        client_id=self.client_id,
                        redirect_port=self.redirect_port,
                        store=store,
                        open_browser=self.open_browser,
                        message_handler=self._message_handler_for(spec.name),
                    )
                )
                listed = await list_all_tools(client)
            return client, listed

        if spec.transport == "stdio" or not spec.is_http or header_bearer(spec.headers):
            return await _open(False)
        try:
            return await _open(False)
        except Exception as first:
            if not self.oauth:
                raise
            needs_auth = await http_auth_challenge(first, spec.url, headers=spec.headers or None)
            if not needs_auth:
                raise
            self.monitor.connection(
                spec.name,
                "oauth_required",
                0,
                0,
                error=_short_error(redact_upstream_error(str(first)), limit=160),
            )
            if store is None:
                raise RuntimeError("OS keychain is required for OAuth MCP servers") from first
            log.info("%s requires OAuth; starting browser login", spec.name)
            return await _open(True)

    async def aclose(self) -> None:
        for task in self._watch_tasks:
            task.cancel()
        if self._watch_tasks:
            await asyncio.gather(*self._watch_tasks, return_exceptions=True)
        self._watch_tasks.clear()
        await self._stack.aclose()

    def _message_handler_for(self, server: str):
        async def _handle(message: Any) -> None:
            if isinstance(message, Exception):
                return
            method = getattr(message, "method", None)
            if method == "notifications/tools/list_changed":
                await self.refresh_server_tools(server)

        return _handle

    def _start_tool_watch(self, name: str, client: Any) -> None:
        self._watch_tasks.append(asyncio.create_task(self._watch_tool_changes(name, client)))

    async def _watch_tool_changes(self, name: str, client: Any) -> None:
        """Follow modern tools/list_changed subscriptions when the server supports them."""

        try:
            async with client.listen(tools_list_changed=True) as subscription:
                async for _event in subscription:
                    await self.refresh_server_tools(name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("%s tools/list_changed subscription unavailable (%s)", name, exc)

    def _replace_server_tools(self, name: str, listed: list[Any]) -> int:
        """Install one server's listed tools and re-apply the enabled-tool selection."""

        from mcptidy.catalog import tool_from_mcp

        for qualified in [key for key, tool in self.tools.items() if tool.server == name]:
            self.tools.pop(qualified, None)
        remaining_elsewhere = len(self.tools)
        remaining = max(0, MAX_TOTAL_TOOLS - remaining_elsewhere)
        if remaining < len(listed):
            log.warning(
                "truncated catalog for %s to %s tools to stay within the %s tool total cap",
                name,
                remaining,
                MAX_TOTAL_TOOLS,
            )
            listed = listed[:remaining]
        previously_disabled = set(self.disabled_tools.get(name, set()))
        current_disabled: set[str] = set()
        accepted = 0
        listed_names: set[str] = set()
        for tool in listed:
            item = tool_from_mcp(name, tool)
            listed_names.add(item.name)
            if not self._tool_enabled(name, item.name):
                current_disabled.add(item.name)
                continue
            self.tools[item.qualified_name] = item
            accepted += 1
        # Keep previously disabled names that are still listed, plus newly refused names.
        # A tool that disappeared is dropped so a later reappearance follows the same rule.
        self.disabled_tools[name] = (previously_disabled & listed_names) | current_disabled
        if self.enabled_tools is not None:
            allowed = self.enabled_tools.get(name, set())
            self.disabled_tools[name] |= listed_names - allowed
        return accepted

    async def _rebuild_search_index(self) -> None:
        indexed = list(self.tools.values())
        self.engine.build(indexed)
        if self.mode == "hybrid":
            await self.engine.ensure_vectors()

    async def refresh_server_tools(self, name: str) -> None:
        """Re-list one connected server and re-apply the enabled-tool selection."""

        client = self._clients.get(name)
        if client is None:
            return
        async with self._catalog_lock:
            if name in self._refreshing:
                self._refresh_pending.add(name)
                return
            self._refreshing.add(name)
        try:
            async with asyncio.timeout(self.connect_timeout):
                listed = await list_all_tools(client, refresh=True)
            async with self._catalog_lock:
                accepted = self._replace_server_tools(name, listed)
                self.errors.pop(name, None)
                if self._catalog_ready:
                    await self._rebuild_search_index()
                log.info("refreshed %s tools from %s", accepted, name)
                self.monitor.write_live()
        except Exception as exc:
            log.warning("failed to refresh tools from %s: %s", name, redact_upstream_error(str(exc)))
        finally:
            rerun = False
            async with self._catalog_lock:
                self._refreshing.discard(name)
                rerun = name in self._refresh_pending
                self._refresh_pending.discard(name)
            if rerun:
                await self.refresh_server_tools(name)

    def _tool_enabled(self, server: str, tool_name: str) -> bool:
        if self.enabled_tools is None:
            return True
        allowed = self.enabled_tools.get(server)
        if allowed is None:
            return False
        return tool_name in allowed

    def _enabled_matches(self, tool_name: str) -> list[IndexedTool]:
        qualified = self.tools.get(tool_name)
        if qualified is not None:
            return [qualified]
        if "/" in tool_name:
            return []
        return sorted(
            (tool for tool in self.tools.values() if tool.name == tool_name),
            key=lambda tool: tool.qualified_name,
        )

    def _disabled_matches(self, tool_name: str) -> list[tuple[str, str]]:
        if "/" in tool_name:
            server, _, bare = tool_name.partition("/")
            if bare in self.disabled_tools.get(server, set()):
                return [(server, bare)]
            return []
        return sorted(
            (server, tool_name)
            for server, names in self.disabled_tools.items()
            if tool_name in names
        )

    def resolve_tool(self, tool_name: str) -> IndexedTool | None:
        matches = self._enabled_matches(tool_name)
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
            return f"Server {server!r} is unavailable: {_short_error(self.errors[server], limit=160)}"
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
        started = time.perf_counter()
        query = "" if query is None else str(query)
        server_name = None if server is None else str(server).strip() or None
        kind = "query"
        result_count = 0
        try:
            if not query.strip():
                if server_name is None:
                    kind = "catalog"
                    result_count = len(self.servers)
                    return self.format_server_catalog()
                kind = "list_server"
                text = self._list_server_tools(server_name, limit)
                if server_name in self.servers and server_name not in self.errors:
                    result_count = min(
                        self._normalize_limit(limit),
                        sum(1 for tool in self.tools.values() if tool.server == server_name),
                    )
                return text
            matches = await self.engine.search(query, limit=limit, server=server_name)
            self._mark_discovered(matches)
            result_count = len(matches)
            text = format_search_results(matches)
            if self.errors:
                failed = ", ".join(
                    f"{name} ({_short_error(err, limit=160)})" for name, err in self.errors.items()
                )
                text += f"\n\nUnavailable servers: {failed}"
            return text
        finally:
            self.monitor.search(
                query=query,
                server=server_name,
                result_count=result_count,
                latency_ms=elapsed_ms(started),
                kind=kind,
            )

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
        started = time.perf_counter()
        requested = "" if tool_name is None else str(tool_name)
        outcome = "success"
        tool: IndexedTool | None = None
        text = ""
        try:
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    outcome = "invalid_arguments"
                    text = "arguments must be a JSON object, not a raw string"
                    return _error_result(text)
            enabled = self._enabled_matches(requested)
            if len(enabled) > 1:
                outcome = "ambiguous_tool"
                options = ", ".join(tool.qualified_name for tool in enabled)
                text = (
                    f"Tool name {requested!r} is ambiguous. "
                    f"Call one of: {options}."
                )
                return _error_result(text)
            if len(enabled) == 1:
                tool = enabled[0]
            else:
                disabled = self._disabled_matches(requested)
                if disabled:
                    outcome = "disabled_tool"
                    names = ", ".join(f"{server}/{bare}" for server, bare in disabled)
                    if len(disabled) == 1:
                        text = (
                            f"Tool {names} is disabled. "
                            "Enable it on the mcptidy setup page, then restart the MCP client."
                        )
                    else:
                        text = (
                            f"Tool {requested!r} is disabled. Matching tools: {names}. "
                            "Enable them on the mcptidy setup page, then restart the MCP client."
                        )
                    return _error_result(text)
                tool = None
            if tool is None:
                outcome = "unknown_tool"
                if self.require_search:
                    text = (
                        f"Unknown tool {requested!r}. "
                        "Run search_tools with a keyword query or a server name to inspect the exact "
                        "tool name and input schema before calling call_tool."
                    )
                    return _error_result(text)
                suggestions = await self.engine.search(requested, limit=5)
                hint = format_search_results(suggestions)
                text = f"Unknown tool {requested!r}. Closest matches:\n{hint}"
                return _error_result(text)
            if self.require_search and (tool.server, tool.name) not in self._discovered:
                outcome = "blocked_require_search"
                text = _undiscovered_tool_message(tool)
                return _error_result(text)
            errors = validate_arguments(tool.input_schema, arguments)
            if errors:
                outcome = "invalid_arguments"
                text = format_schema_hint(tool.qualified_name, tool.input_schema, errors)
                return _error_result(text)
            client = self._clients.get(tool.server)
            if client is None:
                outcome = "server_unavailable"
                text = (
                    f"Upstream server {tool.server!r} is not connected: "
                    f"{_short_error(self.errors.get(tool.server, 'unknown error'), limit=160)}"
                )
                return _error_result(text)
            try:
                if self.call_timeout is None:
                    result = await client.call_tool(tool.name, arguments or {})
                else:
                    result = await client.call_tool(
                        tool.name,
                        arguments or {},
                        read_timeout_seconds=self.call_timeout,
                    )
            except Exception as exc:
                outcome = "upstream_error"
                text = (
                    f"Upstream call failed for {tool.qualified_name}: "
                    f"{_short_error(redact_upstream_error(str(exc)), limit=160)}"
                )
                return _error_result(text)
            upstream_error = bool(getattr(result, "is_error", False))
            if upstream_error:
                outcome = "upstream_error"
            forwarded = _forward_call_result(result)
            text = _monitor_result_text(forwarded)
            # A setup or login tool can change the upstream catalog in this same session.
            await self.refresh_server_tools(tool.server)
            return forwarded
        finally:
            discovered = False
            access = "unknown"
            server_name = None
            bare_tool = None
            if tool is not None:
                discovered = (tool.server, tool.name) in self._discovered
                access = tool.access
                server_name = tool.server
                bare_tool = tool.name
            self.monitor.call(
                tool_name=requested,
                server=server_name,
                tool=bare_tool,
                outcome=outcome,
                access=access,
                latency_ms=elapsed_ms(started),
                result_tokens=result_token_count(text) if text else 0,
                discovered_via_search=discovered,
            )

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


def _text_result(text: str, *, is_error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=is_error)


def _error_result(text: str) -> CallToolResult:
    return _text_result(text, is_error=True)


def _forward_call_result(result: Any) -> CallToolResult:
    """Pass upstream content through, keeping structured content beside text."""

    is_error = bool(getattr(result, "is_error", False))
    structured = getattr(result, "structured_content", None)
    content = [_copy_content_block(block) for block in (getattr(result, "content", None) or [])]
    if not content and structured is not None:
        try:
            content = [TextContent(type="text", text=json.dumps(structured, ensure_ascii=False))]
        except TypeError:
            content = [TextContent(type="text", text=str(structured))]
    if not content:
        if hasattr(result, "model_dump"):
            dumped = json.dumps(result.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
            content = [TextContent(type="text", text=dumped)]
        else:
            content = [TextContent(type="text", text=str(result))]
    return CallToolResult(content=content, structured_content=structured, is_error=is_error)


def _copy_content_block(block: Any) -> TextContent | ImageContent | AudioContent | ResourceLink | EmbeddedResource:
    if isinstance(block, (TextContent, ImageContent, AudioContent, ResourceLink, EmbeddedResource)):
        return block
    kind = getattr(block, "type", None)
    mime = getattr(block, "mimeType", None) or getattr(block, "mime_type", None)
    if kind == "image" or (kind is None and mime and str(mime).startswith("image/") and getattr(block, "data", None)):
        return ImageContent(
            type="image",
            data=str(getattr(block, "data", "")),
            mimeType=str(mime or "application/octet-stream"),
        )
    if kind == "audio":
        mime = getattr(block, "mimeType", None) or getattr(block, "mime_type", None) or "application/octet-stream"
        return AudioContent(type="audio", data=str(getattr(block, "data", "")), mimeType=str(mime))
    if kind == "resource_link":
        return ResourceLink(
            type="resource_link",
            name=str(getattr(block, "name", "") or "resource"),
            uri=str(getattr(block, "uri", "")),
        )
    if kind == "resource":
        resource = getattr(block, "resource", None)
        copied = _copy_resource_contents(resource)
        if copied is not None:
            return EmbeddedResource(type="resource", resource=copied)
    text = getattr(block, "text", None)
    if text is not None:
        return TextContent(type="text", text=str(text))
    if hasattr(block, "model_dump"):
        dumped = json.dumps(block.model_dump(mode="json", by_alias=True, exclude_none=True), ensure_ascii=False)
        return TextContent(type="text", text=dumped)
    return TextContent(type="text", text=str(block))


def _copy_resource_contents(resource: Any) -> TextResourceContents | BlobResourceContents | None:
    if isinstance(resource, (TextResourceContents, BlobResourceContents)):
        return resource
    if resource is None:
        return None
    uri = str(getattr(resource, "uri", "") or "")
    mime = getattr(resource, "mimeType", None) or getattr(resource, "mime_type", None)
    blob = getattr(resource, "blob", None)
    if blob is not None:
        return BlobResourceContents(uri=uri, blob=str(blob), mimeType=mime)
    text = getattr(resource, "text", None)
    if text is not None:
        return TextResourceContents(uri=uri, text=str(text), mimeType=mime)
    return None


def _monitor_result_text(result: CallToolResult) -> str:
    parts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    if result.structured_content is not None:
        try:
            parts.append(json.dumps(result.structured_content, ensure_ascii=False))
        except TypeError:
            parts.append(str(result.structured_content))
    return "\n".join(parts)


def _static_http_credentials(spec: ServerSpec) -> bool:
    if header_bearer(spec.headers):
        return True
    for key, value in spec.headers.items():
        if key.lower() == "authorization" and is_keychain_ref(value):
            return True
    auth = spec.auth if isinstance(spec.auth, dict) else {}
    if str(auth.get("kind") or "") == "api_key":
        return True
    return False


@dataclass
class ProfileSelection:
    enabled_servers: list[str] | None
    enabled_tools: dict[str, set[str]] | None
    disabled_tools: dict[str, set[str]]


def selection_from_profile(profile: str) -> ProfileSelection:
    payload = load_profile(profile)
    enabled_servers = None
    if "enabled_servers" in payload:
        raw_servers = payload.get("enabled_servers")
        enabled_servers = [str(name) for name in raw_servers] if isinstance(raw_servers, list) else []
    enabled_tools = None
    disabled_tools: dict[str, set[str]] = {}
    raw_tools = payload.get("enabled_tools")
    listed = payload.get("server_tools") if isinstance(payload.get("server_tools"), dict) else {}
    if isinstance(raw_tools, dict):
        enabled_tools = {}
        for server, names in raw_tools.items():
            allowed = {str(name) for name in names} if isinstance(names, list) else set()
            enabled_tools[str(server)] = allowed
            catalog = listed.get(server) if isinstance(listed, dict) else None
            known: set[str] = set()
            if isinstance(catalog, list):
                for item in catalog:
                    if isinstance(item, dict) and item.get("name"):
                        known.add(str(item["name"]))
                    elif isinstance(item, str):
                        known.add(item)
            disabled_tools[str(server)] = known - allowed if known else set()
    return ProfileSelection(
        enabled_servers=enabled_servers,
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
    )


def servers_from_profile(profile: str) -> dict[str, ServerSpec]:
    payload = load_profile(profile)
    wrapped = payload.get("wrapped_servers") or {}
    if not isinstance(wrapped, dict) or not wrapped:
        raise RuntimeError(f"Profile {profile!r} has no wrapped servers")
    selection = selection_from_profile(profile)
    allowed = None if selection.enabled_servers is None else set(selection.enabled_servers)
    servers: dict[str, ServerSpec] = {}
    for name, raw in wrapped.items():
        if allowed is not None and name not in allowed:
            continue
        if not isinstance(raw, dict):
            raise RuntimeError(f"Profile {profile!r} server {name!r} is not an object")
        servers[name] = parse_server(name, raw)
    if not servers:
        raise RuntimeError(f"Profile {profile!r} has no enabled wrapped servers")
    return servers


def _short_error(message: str, limit: int = _ERROR_SNIPPET) -> str:
    text = " ".join(redact_upstream_error(str(message)).split())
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
    async def call_tool(tool_name: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
        """Call a wrapped MCP tool by name with a flat arguments object."""
        return await runtime.call_tool(tool_name, arguments)

    return mcp


async def _heartbeat(runtime: ProxyRuntime) -> None:
    while True:
        await asyncio.sleep(5)
        runtime.monitor.write_live()


async def run_stdio(runtime: ProxyRuntime) -> None:
    await runtime.start()
    mcp = build_mcp_server(runtime)
    heartbeat: asyncio.Task[None] | None = None
    if runtime.monitor.enabled:
        heartbeat = asyncio.create_task(_heartbeat(runtime))
    try:
        await mcp.run_stdio_async()
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
        runtime.monitor.close()
        await runtime.aclose()

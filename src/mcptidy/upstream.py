"""Connect to upstream MCP servers over stdio or Streamable HTTP."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.client.oauth import BearerAuth, BrowserAuth, Discovery, OAuthSteps, RegisteredClient, StepContext

from mcptidy.catalog import BoundListedTool, IndexedTool, bound_listed_tool, serialize_listed_tool, tool_from_mcp
from mcptidy.config import ServerSpec
from mcptidy.keychain import assert_secure_keyring
from mcptidy.limits import MAX_CURSOR_CHARS, MAX_LIST_PAGES, MAX_TOOLS_PER_SERVER
from mcptidy.log import get_logger
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.redact import redact_upstream_error

log = get_logger("mcptidy.upstream")

DEFAULT_TIMEOUT = 25.0


class UpstreamError(Exception):
    """A single upstream server failed to start, authenticate, or list tools."""


def resolve_stdio_command(command: str) -> str:
    """Resolve Windows .cmd/.exe shims; leave POSIX commands unchanged."""

    if sys.platform != "win32":
        return command
    found = shutil.which(command)
    return found or command


def stdio_env(extra: dict[str, str] | None) -> dict[str, str] | None:
    """Return configured stdio overrides. The MCP SDK merges them over its default environment."""

    return extra or None


def oauth_verbose_logging() -> bool:
    return log.isEnabledFor(logging.DEBUG)


async def open_oauth_start_url(url: str, *, open_browser: bool = True) -> None:
    """Print the local OAuth start URL. The full authorize URL, including state, stays off stderr."""

    print(f"Open this URL to authorize: {url}", file=sys.stderr, flush=True)
    if open_browser:
        webbrowser.open(url)


def header_bearer(headers: dict[str, str]) -> str | None:
    for key, value in headers.items():
        if key.lower() == "authorization" and value.lower().startswith("bearer "):
            token = value.split(" ", 1)[1].strip()
            return token or None
    return None


class PreRegisteredClientSteps(OAuthSteps):
    """Attach a pre-registered client id to the issuer discovered for this MCP server."""

    def __init__(self, client_id: str) -> None:
        self.client_id = client_id

    async def get_client(self, ctx: StepContext, discovery: Discovery, scopes: Sequence[str], /) -> RegisteredClient:
        return RegisteredClient(
            issuer=discovery.authorization_server.issuer,
            client_id=self.client_id,
        )


def build_http_auth(
    spec: ServerSpec,
    *,
    oauth: bool,
    client_id: str | None = None,
    redirect_port: int | None = None,
    store: KeyringOAuthStore | None = None,
    open_browser: bool = True,
) -> Any:
    token = header_bearer(spec.headers)
    if token:
        return BearerAuth(token)
    if not oauth:
        return None
    assert_secure_keyring()
    store = store or KeyringOAuthStore()
    redirect_uri = None
    if redirect_port:
        redirect_uri = f"http://127.0.0.1:{redirect_port}/oauth/{{issuer_hash}}/callback"
    # Discover the authorization server first, then bind --client-id to that issuer.
    # Omitting --client-id keeps the SDK default: Dynamic Client Registration.
    steps = PreRegisteredClientSteps(client_id) if client_id else None
    open_url: Callable[[str], Awaitable[object]] | None
    if oauth_verbose_logging() and open_browser:
        # Verbose mode keeps the SDK helper, which prints the full authorize URL.
        open_url = None
    else:

        async def _open_start(url: str) -> None:
            await open_oauth_start_url(url, open_browser=open_browser)

        open_url = _open_start
    return BrowserAuth(
        "mcptidy",
        store=store,
        redirect_uri=redirect_uri,
        steps=steps,
        open_url=open_url,
    )


@asynccontextmanager
async def connect_spec(
    spec: ServerSpec,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    oauth: bool = False,
    client_id: str | None = None,
    redirect_port: int | None = None,
    store: KeyringOAuthStore | None = None,
    open_browser: bool = True,
) -> AsyncIterator[Client]:
    if spec.transport == "stdio":
        if not spec.command:
            raise UpstreamError(f"{spec.name}: missing command")
        params = StdioServerParameters(
            command=resolve_stdio_command(spec.command),
            args=spec.args,
            env=stdio_env(spec.env),
            cwd=spec.cwd,
        )
        client = Client(params, read_timeout_seconds=timeout)
    elif spec.url:
        auth = None
        token = header_bearer(spec.headers)
        if token:
            auth = BearerAuth(token)
        elif oauth:
            auth = build_http_auth(
                spec,
                oauth=True,
                client_id=client_id,
                redirect_port=redirect_port,
                store=store,
                open_browser=open_browser,
            )
        if spec.headers:
            try:
                async with _connected_http_client(spec, timeout, auth) as client:
                    yield client
            except Exception as exc:
                raise UpstreamError(f"{spec.name}: {exc}") from exc
            return
        client_kwargs: dict[str, Any] = {"read_timeout_seconds": timeout}
        if auth is not None:
            client_kwargs["auth"] = auth
        client = Client(spec.url, **client_kwargs)
    else:
        raise UpstreamError(f"{spec.name}: unsupported transport {spec.transport}")

    try:
        async with client:
            yield client
    except Exception as exc:
        raise UpstreamError(f"{spec.name}: {redact_upstream_error(str(exc))}") from exc


@asynccontextmanager
async def _connected_http_client(spec: ServerSpec, timeout: float, auth: Any) -> AsyncIterator[Client]:
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    client_kwargs: dict[str, Any] = {"headers": spec.headers, "timeout": timeout}
    if auth is not None:
        client_kwargs["auth"] = auth
    async with httpx2.AsyncClient(**client_kwargs) as http_client:
        transport = streamable_http_client(spec.url or "", http_client=http_client)
        async with Client(transport, read_timeout_seconds=timeout) as client:
            yield client


async def list_all_tools(
    client: Client,
    *,
    max_tools: int = MAX_TOOLS_PER_SERVER,
    max_pages: int = MAX_LIST_PAGES,
) -> list[BoundListedTool]:
    """List upstream tools with page, count, and per-tool size caps."""

    tools: list[BoundListedTool] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    skipped = 0
    pages = 0
    tool_limit = max(0, int(max_tools))
    page_limit = max(1, int(max_pages))
    truncated = False
    while True:
        if pages >= page_limit or len(tools) >= tool_limit:
            truncated = True
            break
        pages += 1
        result = await client.list_tools(cursor=cursor)
        page_tools = list(getattr(result, "tools", None) or [])
        for index, raw in enumerate(page_tools):
            if len(tools) >= tool_limit:
                truncated = True
                break
            bounded = bound_listed_tool(raw)
            if bounded is None:
                skipped += 1
                continue
            tools.append(bounded)
            if len(tools) >= tool_limit and (index + 1 < len(page_tools) or getattr(result, "next_cursor", None)):
                truncated = True
                break
        next_cursor = getattr(result, "next_cursor", None)
        if truncated or not next_cursor:
            break
        cursor_text = str(next_cursor)
        if len(cursor_text) > MAX_CURSOR_CHARS or cursor_text in seen_cursors:
            log.warning("stopped listing tools after an invalid or repeated pagination cursor")
            truncated = True
            break
        seen_cursors.add(cursor_text)
        cursor = cursor_text
    if pages >= page_limit and truncated:
        log.warning("stopped listing tools after %s pages", page_limit)
    if skipped:
        log.warning("skipped %s upstream tools that exceeded catalog size limits", skipped)
    if truncated and len(tools) >= tool_limit:
        log.warning("truncated upstream catalog at %s tools", tool_limit)
    return tools


async def fetch_server_tools(
    spec: ServerSpec,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    oauth: bool = False,
) -> tuple[list[IndexedTool], list[dict[str, Any]]]:
    async with connect_spec(spec, timeout=timeout, oauth=oauth) as client:
        listed = await asyncio.wait_for(list_all_tools(client), timeout=timeout)
        indexed = [tool_from_mcp(spec.name, tool) for tool in listed]
        raw = [serialize_listed_tool(tool) for tool in listed]
        return indexed, raw


async def call_upstream_tool(client: Client, name: str, arguments: dict[str, Any] | None) -> Any:
    return await client.call_tool(name, arguments or {})

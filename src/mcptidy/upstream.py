"""Connect to upstream MCP servers over stdio, Streamable HTTP, or legacy SSE."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import threading
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.client.oauth import BearerAuth, BrowserAuth, Discovery, OAuthSteps, RegisteredClient, StepContext
from mcp.client.stdio import stdio_client

from mcptidy.auth_detect import exception_indicates_http_auth, probe_http_auth_challenge
from mcptidy.catalog import BoundListedTool, IndexedTool, bound_listed_tool, serialize_listed_tool, tool_from_mcp
from mcptidy.config import ServerSpec
from mcptidy.keychain import assert_secure_keyring
from mcptidy.limits import MAX_CURSOR_CHARS, MAX_LIST_PAGES, MAX_TOOLS_PER_SERVER
from mcptidy.log import get_logger
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.redact import redact_upstream_error

log = get_logger("mcptidy.upstream")

DEFAULT_TIMEOUT = 25.0
# Tool calls on a long-lived serve/proxy session have no timeout unless --call-timeout is set.
DEFAULT_CALL_TIMEOUT = None
# Long-lived serve sessions can sit idle between tool calls. Legacy SSE uses this
# as the gap allowed between events, so keep it well above a typical idle period.
SSE_READ_TIMEOUT = 3600.0
_SSE_TRANSPORTS = frozenset({"sse"})
_USE_CONNECT_TIMEOUT = object()


class UpstreamError(Exception):
    """A single upstream server failed to start, authenticate, or list tools."""


def resolve_stdio_command(command: str) -> str:
    """Resolve Windows .cmd/.exe shims; leave POSIX commands unchanged."""

    if sys.platform != "win32":
        return command
    found = shutil.which(command)
    return found or command


class _RedactingStdioErrlog:
    """Capture child stderr through a pipe and write a redacted copy to stderr."""

    def __init__(self) -> None:
        self._read_fd, self._write_fd = os.pipe()
        self._closed = False
        self._thread = threading.Thread(target=self._pump, name="mcptidy-stdio-stderr", daemon=True)
        self._thread.start()

    def fileno(self) -> int:
        return self._write_fd

    def write(self, data: str | bytes) -> int:
        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        encoded = text.encode("utf-8", errors="replace")
        os.write(self._write_fd, encoded)
        return len(data)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.close(self._write_fd)
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _pump(self) -> None:
        try:
            with os.fdopen(self._read_fd, "r", encoding="utf-8", errors="replace") as reader:
                for line in reader:
                    sys.stderr.write(redact_upstream_error(line))
                    sys.stderr.flush()
        except OSError:
            return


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


def preferred_http_transport(spec: ServerSpec) -> str:
    """Return the first HTTP transport to try for this server."""

    if spec.transport in _SSE_TRANSPORTS:
        return "sse"
    return "streamable-http"


def fallback_http_transport(transport: str) -> str:
    return "streamable-http" if transport == "sse" else "sse"


def _session_read_timeout(
    timeout: float,
    session_read_timeout: float | None | object,
) -> float | None:
    if session_read_timeout is _USE_CONNECT_TIMEOUT:
        return timeout
    if session_read_timeout is None:
        return None
    return float(session_read_timeout)


def _client_kwargs(timeout: float | None, message_handler: Any | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"read_timeout_seconds": timeout}
    if message_handler is not None:
        kwargs["message_handler"] = message_handler
    return kwargs


def _http_timeout(connect_timeout: float, read_timeout: float | None) -> Any:
    import httpx2

    return httpx2.Timeout(connect_timeout, read=read_timeout)


@asynccontextmanager
async def connect_spec(
    spec: ServerSpec,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    session_read_timeout: float | None | object = _USE_CONNECT_TIMEOUT,
    oauth: bool = False,
    client_id: str | None = None,
    redirect_port: int | None = None,
    store: KeyringOAuthStore | None = None,
    open_browser: bool = True,
    message_handler: Any | None = None,
) -> AsyncIterator[Client]:
    read_timeout = _session_read_timeout(timeout, session_read_timeout)
    if spec.transport == "stdio":
        if not spec.command:
            raise UpstreamError(f"{spec.name}: missing command")
        params = StdioServerParameters(
            command=resolve_stdio_command(spec.command),
            args=spec.args,
            env=stdio_env(spec.env),
            cwd=spec.cwd,
        )
        errlog = _RedactingStdioErrlog()
        client = Client(stdio_client(params, errlog=errlog), **_client_kwargs(read_timeout, message_handler))
        try:
            async with client:
                yield client
        except Exception as exc:
            raise UpstreamError(f"{spec.name}: {redact_upstream_error(str(exc))}") from exc
        finally:
            errlog.close()
        return
    if not spec.url:
        raise UpstreamError(f"{spec.name}: unsupported transport {spec.transport}")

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
    try:
        async with _connected_http_client(
            spec,
            timeout,
            auth,
            message_handler=message_handler,
            read_timeout=read_timeout,
        ) as client:
            yield client
    except Exception as exc:
        raise UpstreamError(f"{spec.name}: {redact_upstream_error(str(exc))}") from exc


@asynccontextmanager
async def _connected_http_client(
    spec: ServerSpec,
    timeout: float,
    auth: Any,
    *,
    message_handler: Any | None = None,
    read_timeout: float | None = None,
) -> AsyncIterator[Client]:
    preferred = preferred_http_transport(spec)
    fallback = fallback_http_transport(preferred)
    stack = AsyncExitStack()
    try:
        try:
            client = await stack.enter_async_context(
                _open_http_transport(spec, timeout, auth, preferred, message_handler, read_timeout)
            )
        except Exception as first:
            await stack.aclose()
            stack = AsyncExitStack()
            if exception_indicates_http_auth(first):
                raise
            # mcp 2.x often wraps a 401 as a TaskGroup error. Probe before treating
            # that as a transport mismatch, so Streamable HTTP OAuth is not retried as SSE.
            if spec.url and await probe_http_auth_challenge(
                spec.url,
                timeout=min(timeout, 5.0),
                headers=spec.headers or None,
            ):
                raise
            log.info(
                "%s %s connect failed (%s); trying %s",
                spec.name,
                preferred,
                redact_upstream_error(str(first)),
                fallback,
            )
            try:
                client = await stack.enter_async_context(
                    _open_http_transport(spec, timeout, auth, fallback, message_handler, read_timeout)
                )
            except Exception as second:
                raise RuntimeError(
                    f"{preferred} failed ({redact_upstream_error(str(first))}); "
                    f"{fallback} fallback failed ({redact_upstream_error(str(second))})"
                ) from second
            log.info("%s connected with %s after %s failed", spec.name, fallback, preferred)
        yield client
    finally:
        await stack.aclose()


@asynccontextmanager
async def _open_http_transport(
    spec: ServerSpec,
    timeout: float,
    auth: Any,
    transport_name: str,
    message_handler: Any | None,
    read_timeout: float | None,
) -> AsyncIterator[Client]:
    import httpx2
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client

    url = spec.url or ""
    client_kwargs = _client_kwargs(read_timeout, message_handler)
    http_timeout = _http_timeout(timeout, read_timeout)
    if transport_name == "sse":
        sse_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "sse_read_timeout": max(timeout, SSE_READ_TIMEOUT),
        }
        if spec.headers:
            sse_kwargs["headers"] = spec.headers
        if auth is not None:
            sse_kwargs["auth"] = auth
        async with Client(sse_client(url, **sse_kwargs), **client_kwargs) as client:
            yield client
        return

    http_kwargs: dict[str, Any] = {"timeout": http_timeout}
    if spec.headers:
        http_kwargs["headers"] = spec.headers
    if auth is not None:
        http_kwargs["auth"] = auth
    async with httpx2.AsyncClient(**http_kwargs) as http_client:
        transport = streamable_http_client(url, http_client=http_client)
        async with Client(transport, **client_kwargs) as client:
            yield client


async def list_all_tools(
    client: Client,
    *,
    max_tools: int = MAX_TOOLS_PER_SERVER,
    max_pages: int = MAX_LIST_PAGES,
    refresh: bool = False,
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
        list_kwargs: dict[str, Any] = {"cursor": cursor}
        if refresh:
            list_kwargs["cache_mode"] = "refresh"
        result = await client.list_tools(**list_kwargs)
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

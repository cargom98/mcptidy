from __future__ import annotations

import json
import socket
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from mcp.shared.exceptions import MCPError

from mcptidy.audit import audit_config
from mcptidy.auth_detect import (
    exception_indicates_http_auth,
    exception_indicates_transport_failure,
    http_auth_challenge,
    probe_http_auth_challenge,
    response_requires_auth,
)
from mcptidy.config import ServerSpec
from mcptidy.runtime import ProxyRuntime
from mcptidy.upstream import UpstreamError


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _StatusHandler(BaseHTTPRequestHandler):
    status_code = 401
    body = b""
    extra_headers: dict[str, str] = {}

    def do_POST(self) -> None:  # noqa: N802
        self.send_response(self.status_code)
        for key, value in self.extra_headers.items():
            self.send_header(key, value)
        self.send_header("content-length", str(len(self.body)))
        self.end_headers()
        if self.body:
            self.wfile.write(self.body)

    def do_GET(self) -> None:  # noqa: N802
        self.do_POST()

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return


def _serve(status_code: int, *, body: bytes = b"", headers: dict[str, str] | None = None):
    port = _free_port()

    handler = type(
        "Handler",
        (_StatusHandler,),
        {"status_code": status_code, "body": body, "extra_headers": headers or {}},
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{port}/mcp"


def _http_status_error(status: int, url: str = "http://127.0.0.1/mcp") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    headers = {"WWW-Authenticate": 'Bearer realm="mcp"'} if status in {401, 403} else {}
    response = httpx.Response(status, request=request, headers=headers)
    return httpx.HTTPStatusError(f"Client error '{status}' for url '{url}'", request=request, response=response)


def _wrapped_mcp_error(message: str = "Server returned an error response") -> UpstreamError:
    inner = MCPError(-32603, message)
    inner_group = ExceptionGroup("unhandled errors in a TaskGroup", [inner])
    group = ExceptionGroup("unhandled errors in a TaskGroup", [inner_group])
    return UpstreamError(f"remote: {group}")


def test_wrapped_http_status_error_401_is_auth() -> None:
    wrapped = ExceptionGroup("unhandled errors in a TaskGroup", [_http_status_error(401)])
    outer = UpstreamError("remote: unhandled errors in a TaskGroup (1 sub-exception)")
    outer.__cause__ = wrapped
    assert exception_indicates_http_auth(outer) is True


def test_wrapped_http_status_error_403_is_auth() -> None:
    wrapped = ExceptionGroup("taskgroup", [_http_status_error(403)])
    assert exception_indicates_http_auth(wrapped) is True


def test_wrapped_mcp_unauthorized_message_is_auth() -> None:
    inner = MCPError(-32001, "Unauthorized")
    wrapped = ExceptionGroup("unhandled errors in a TaskGroup", [inner])
    outer = UpstreamError("remote: unhandled errors in a TaskGroup (1 sub-exception)")
    outer.__cause__ = wrapped
    assert exception_indicates_http_auth(outer) is True


def test_generic_wrapped_mcp_error_is_not_auth_by_itself() -> None:
    assert exception_indicates_http_auth(_wrapped_mcp_error()) is False


def test_http_500_status_error_is_not_auth() -> None:
    wrapped = ExceptionGroup("taskgroup", [_http_status_error(500)])
    assert exception_indicates_http_auth(wrapped) is False


def test_connection_refused_is_not_auth() -> None:
    refused = ConnectionRefusedError("[Errno 111] Connect call failed ('127.0.0.1', 1)")
    wrapped = ExceptionGroup("taskgroup", [refused])
    outer = UpstreamError("remote: unhandled errors in a TaskGroup (1 sub-exception)")
    outer.__cause__ = wrapped
    assert exception_indicates_http_auth(outer) is False
    assert exception_indicates_transport_failure(outer) is True


def test_server_name_containing_oauth_does_not_imply_auth() -> None:
    exc = UpstreamError("oauthdemo: unhandled errors in a TaskGroup (1 sub-exception)")
    assert exception_indicates_http_auth(exc) is False


def test_response_requires_auth_for_401_and_bearer_403() -> None:
    assert response_requires_auth(401, {}) is True
    assert response_requires_auth(403, {"WWW-Authenticate": "Bearer error=insufficient_scope"}) is True
    assert response_requires_auth(403, {}, "Invalid Origin header") is False
    assert response_requires_auth(500, {}) is False


@pytest.mark.asyncio
async def test_probe_detects_live_401_and_ignores_500() -> None:
    auth_httpd, auth_url = _serve(
        401,
        headers={"WWW-Authenticate": 'Bearer resource_metadata="http://127.0.0.1/.well-known/oauth-protected-resource"'},
    )
    err_httpd, err_url = _serve(500, body=b"boom")
    try:
        assert await probe_http_auth_challenge(auth_url) is True
        assert await probe_http_auth_challenge(err_url) is False
        generic = _wrapped_mcp_error()
        assert await http_auth_challenge(generic, auth_url) is True
        assert await http_auth_challenge(generic, err_url) is False
    finally:
        auth_httpd.shutdown()
        err_httpd.shutdown()


class _FakeListed:
    def __init__(self) -> None:
        self.tools: list = []
        self.next_cursor = None


class _FakeClient:
    async def list_tools(self, cursor=None):
        return _FakeListed()


@pytest.mark.asyncio
async def test_runtime_retries_oauth_after_wrapped_401(monkeypatch) -> None:
    httpd, url = _serve(
        401,
        headers={"WWW-Authenticate": 'Bearer resource_metadata="http://example.invalid/prm"'},
    )
    oauth_calls: list[bool] = []
    real_connect = __import__("mcptidy.upstream", fromlist=["connect_spec"]).connect_spec

    @asynccontextmanager
    async def _connect(spec, *, oauth=False, **kwargs):
        oauth_calls.append(oauth)
        if oauth:
            yield _FakeClient()
            return
        async with real_connect(spec, oauth=False, **kwargs) as client:
            yield client

    monkeypatch.setattr("mcptidy.runtime.connect_spec", _connect)
    spec = ServerSpec(name="remote", raw={"url": url}, transport="http", url=url)
    runtime = ProxyRuntime({"remote": spec}, oauth=True)
    try:
        client, listed = await runtime._connect_and_list(spec, store=object())  # type: ignore[arg-type]
        assert listed == []
        assert client is not None
        assert oauth_calls == [False, True]
    finally:
        await runtime.aclose()
        httpd.shutdown()


@pytest.mark.asyncio
async def test_runtime_does_not_retry_oauth_on_http_500(monkeypatch) -> None:
    httpd, url = _serve(500, body=b"boom")
    oauth_calls: list[bool] = []
    real_connect = __import__("mcptidy.upstream", fromlist=["connect_spec"]).connect_spec

    @asynccontextmanager
    async def _connect(spec, *, oauth=False, **kwargs):
        oauth_calls.append(oauth)
        async with real_connect(spec, oauth=oauth, **kwargs) as client:
            yield client

    monkeypatch.setattr("mcptidy.runtime.connect_spec", _connect)
    spec = ServerSpec(name="remote", raw={"url": url}, transport="http", url=url)
    runtime = ProxyRuntime({"remote": spec}, oauth=True)
    try:
        with pytest.raises(UpstreamError):
            await runtime._connect_and_list(spec, store=object())  # type: ignore[arg-type]
        assert oauth_calls == [False]
    finally:
        await runtime.aclose()
        httpd.shutdown()


@pytest.mark.asyncio
async def test_runtime_does_not_retry_oauth_on_connection_refused(monkeypatch) -> None:
    url = "http://127.0.0.1:1/mcp"
    oauth_calls: list[bool] = []
    real_connect = __import__("mcptidy.upstream", fromlist=["connect_spec"]).connect_spec

    @asynccontextmanager
    async def _connect(spec, *, oauth=False, **kwargs):
        oauth_calls.append(oauth)
        async with real_connect(spec, oauth=oauth, **kwargs) as client:
            yield client

    monkeypatch.setattr("mcptidy.runtime.connect_spec", _connect)
    spec = ServerSpec(name="remote", raw={"url": url}, transport="http", url=url)
    runtime = ProxyRuntime({"remote": spec}, oauth=True)
    try:
        with pytest.raises(UpstreamError):
            await runtime._connect_and_list(spec, store=object())  # type: ignore[arg-type]
        assert oauth_calls == [False]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_runtime_fail_closed_without_keychain_on_401() -> None:
    httpd, url = _serve(401, headers={"WWW-Authenticate": "Bearer"})
    spec = ServerSpec(name="remote", raw={"url": url}, transport="http", url=url)
    runtime = ProxyRuntime({"remote": spec}, oauth=True)
    try:
        with pytest.raises(RuntimeError, match="OS keychain is required"):
            await runtime._connect_and_list(spec, store=None)
    finally:
        await runtime.aclose()
        httpd.shutdown()


@pytest.mark.asyncio
async def test_runtime_no_oauth_flag_does_not_retry() -> None:
    httpd, url = _serve(401, headers={"WWW-Authenticate": "Bearer"})
    spec = ServerSpec(name="remote", raw={"url": url}, transport="http", url=url)
    runtime = ProxyRuntime({"remote": spec}, oauth=False)
    try:
        with pytest.raises(UpstreamError):
            await runtime._connect_and_list(spec, store=None)
    finally:
        await runtime.aclose()
        httpd.shutdown()


@pytest.mark.asyncio
async def test_audit_marks_wrapped_401_as_auth_required(tmp_path) -> None:
    httpd, url = _serve(
        401,
        headers={"WWW-Authenticate": 'Bearer resource_metadata="http://127.0.0.1/.well-known/oauth-protected-resource"'},
    )
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"remote": {"url": url}}}), encoding="utf-8")
    try:
        report = await audit_config(config_path=str(config), client=None, timeout=10)
        row = report["servers"][0]
        assert row["status"] == "auth_required"
        assert "needs authentication" in (row["error"] or "")
    finally:
        httpd.shutdown()


@pytest.mark.asyncio
async def test_audit_marks_http_500_as_error_not_auth(tmp_path) -> None:
    httpd, url = _serve(500, body=b"boom")
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"remote": {"url": url}}}), encoding="utf-8")
    try:
        report = await audit_config(config_path=str(config), client=None, timeout=10)
        row = report["servers"][0]
        assert row["status"] == "error"
    finally:
        httpd.shutdown()

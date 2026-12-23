from __future__ import annotations

import json
import socket
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.client.oauth import InMemoryOAuthStore

from mcptidy.config import ServerSpec
from mcptidy.runtime import ProxyRuntime
from mcptidy.upstream import UpstreamError, build_http_auth, connect_spec, header_bearer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _RecordingHandler(BaseHTTPRequestHandler):
    recorded: list[dict[str, str]] = []
    status_code = 500
    body = b"boom"
    extra_headers: dict[str, str] = {}
    routes: dict[str, tuple[int, bytes, dict[str, str]]] = {}

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        headers = {key.lower(): value for key, value in self.headers.items()}
        type(self).recorded.append(headers)
        status, body, extra = type(self).routes.get(
            self.path.split("?", 1)[0],
            (type(self).status_code, type(self).body, type(self).extra_headers),
        )
        self.send_response(status)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return


def _serve(
    *,
    status_code: int = 500,
    body: bytes = b"boom",
    headers: dict[str, str] | None = None,
    routes: dict[str, tuple[int, bytes, dict[str, str]]] | None = None,
):
    port = _free_port()
    handler = type(
        "Handler",
        (_RecordingHandler,),
        {
            "recorded": [],
            "status_code": status_code,
            "body": body,
            "extra_headers": headers or {},
            "routes": routes or {},
        },
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, handler, f"http://127.0.0.1:{port}"


class _FakeListed:
    def __init__(self) -> None:
        self.tools: list = []
        self.next_cursor = None


class _FakeClient:
    async def list_tools(self, cursor=None):
        return _FakeListed()


def test_header_bearer_detects_authorization_header() -> None:
    assert header_bearer({"Authorization": "Bearer secret-token"}) == "secret-token"
    assert header_bearer({"authorization": "bearer other"}) == "other"
    assert header_bearer({"X-Request-Id": "abc"}) is None
    assert header_bearer({"Authorization": "Basic abc"}) is None


@pytest.mark.asyncio
async def test_runtime_retries_oauth_after_401_with_non_auth_headers(monkeypatch) -> None:
    httpd, _handler, origin = _serve(
        status_code=401,
        body=b"",
        headers={"WWW-Authenticate": 'Bearer resource_metadata="http://example.invalid/prm"'},
    )
    url = f"{origin}/mcp"
    oauth_calls: list[bool] = []
    real_connect = connect_spec

    @asynccontextmanager
    async def _connect(spec, *, oauth=False, **kwargs):
        oauth_calls.append(oauth)
        if oauth:
            yield _FakeClient()
            return
        async with real_connect(spec, oauth=False, **kwargs) as client:
            yield client

    monkeypatch.setattr("mcptidy.runtime.connect_spec", _connect)
    spec = ServerSpec(
        name="remote",
        raw={"url": url, "headers": {"X-Request-Id": "trace-1"}},
        transport="http",
        url=url,
        headers={"X-Request-Id": "trace-1"},
    )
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
async def test_runtime_does_not_retry_oauth_when_bearer_header_is_configured(monkeypatch) -> None:
    httpd, _handler, origin = _serve(
        status_code=401,
        body=b"",
        headers={"WWW-Authenticate": "Bearer"},
    )
    url = f"{origin}/mcp"
    oauth_calls: list[bool] = []
    real_connect = connect_spec

    @asynccontextmanager
    async def _connect(spec, *, oauth=False, **kwargs):
        oauth_calls.append(oauth)
        async with real_connect(spec, oauth=oauth, **kwargs) as client:
            yield client

    monkeypatch.setattr("mcptidy.runtime.connect_spec", _connect)
    spec = ServerSpec(
        name="remote",
        raw={"url": url},
        transport="http",
        url=url,
        headers={"Authorization": "Bearer static-token", "X-Request-Id": "trace-1"},
    )
    runtime = ProxyRuntime({"remote": spec}, oauth=True)
    try:
        with pytest.raises(UpstreamError):
            await runtime._connect_and_list(spec, store=object())  # type: ignore[arg-type]
        assert oauth_calls == [False]
    finally:
        await runtime.aclose()
        httpd.shutdown()


class _MemoryKeyring:
    priority = 1.0

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._data.pop((service, username), None)


@pytest.mark.asyncio
async def test_runtime_start_prepares_keychain_for_http_servers_with_non_auth_headers(monkeypatch) -> None:
    seen: dict[str, object] = {}
    backend = _MemoryKeyring()
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    monkeypatch.setattr("keyring.get_password", backend.get_password)
    monkeypatch.setattr("keyring.set_password", backend.set_password)
    monkeypatch.setattr("keyring.delete_password", backend.delete_password)

    async def _connect_and_list(self, spec, store):
        seen["store"] = store
        return _FakeClient(), []

    monkeypatch.setattr(ProxyRuntime, "_connect_and_list", _connect_and_list)
    spec = ServerSpec(
        name="remote",
        raw={"url": "https://example.invalid/mcp"},
        transport="http",
        url="https://example.invalid/mcp",
        headers={"X-Request-Id": "trace-1"},
    )
    runtime = ProxyRuntime({"remote": spec}, oauth=True, mode="bm25")
    try:
        await runtime.start()
        assert seen["store"] is not None
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_bearer_auth_forwards_other_configured_headers() -> None:
    httpd, handler, origin = _serve(status_code=500, body=b"boom")
    url = f"{origin}/mcp"
    spec = ServerSpec(
        name="remote",
        raw={"url": url},
        transport="http",
        url=url,
        headers={"Authorization": "Bearer static-token", "X-Request-Id": "trace-1"},
    )
    try:
        with pytest.raises(UpstreamError):
            async with connect_spec(spec, timeout=5, oauth=False):
                pass
        assert handler.recorded, "upstream server received no request"
        sent = handler.recorded[0]
        assert sent.get("authorization") == "Bearer static-token"
        assert sent.get("x-request-id") == "trace-1"
    finally:
        httpd.shutdown()


@pytest.mark.asyncio
async def test_oauth_connect_forwards_non_auth_headers(monkeypatch) -> None:
    httpd, handler, origin = _serve(status_code=500, body=b"boom")
    url = f"{origin}/mcp"
    spec = ServerSpec(
        name="remote",
        raw={"url": url},
        transport="http",
        url=url,
        headers={"X-Request-Id": "trace-1"},
    )
    monkeypatch.setattr("mcptidy.upstream.assert_secure_keyring", lambda: None)
    try:
        with pytest.raises(UpstreamError):
            async with connect_spec(spec, timeout=5, oauth=True, store=InMemoryOAuthStore()):
                pass
        assert handler.recorded, "upstream server received no request"
        assert handler.recorded[0].get("x-request-id") == "trace-1"
    finally:
        httpd.shutdown()


def test_stdio_env_returns_overrides_without_copying_process_environ() -> None:
    from mcptidy.upstream import stdio_env

    extra = {"MCPTIDY_TEST_ENV": "1"}
    assert stdio_env(None) is None
    assert stdio_env({}) is None
    assert stdio_env(extra) is extra


@pytest.mark.asyncio
async def test_oauth_start_url_omits_authorize_state(capsys, monkeypatch) -> None:
    from mcptidy.upstream import open_oauth_start_url

    opened: list[str] = []
    monkeypatch.setattr("mcptidy.upstream.webbrowser.open", lambda url: opened.append(url) or True)
    start = "http://127.0.0.1:8765/abc123"
    await open_oauth_start_url(start, open_browser=True)
    captured = capsys.readouterr()
    assert start in captured.err
    assert "state=" not in captured.err
    assert "authorize" not in captured.err.lower() or start in captured.err
    assert opened == [start]


def test_build_http_auth_prints_start_url_unless_verbose(monkeypatch) -> None:
    from mcptidy.upstream import build_http_auth

    monkeypatch.setattr("mcptidy.upstream.assert_secure_keyring", lambda: None)
    spec = ServerSpec(
        name="remote",
        raw={"url": "https://mcp.example/mcp"},
        transport="http",
        url="https://mcp.example/mcp",
    )
    quiet = build_http_auth(spec, oauth=True, store=InMemoryOAuthStore(), open_browser=True)
    assert quiet._app._handler.keywords.get("open_url") is not None
    monkeypatch.setattr("mcptidy.upstream.oauth_verbose_logging", lambda: True)
    verbose = build_http_auth(spec, oauth=True, store=InMemoryOAuthStore(), open_browser=True)
    assert verbose._app._handler.keywords.get("open_url") is None


def test_build_http_auth_without_client_id_keeps_dynamic_registration(monkeypatch) -> None:
    monkeypatch.setattr("mcptidy.upstream.assert_secure_keyring", lambda: None)
    spec = ServerSpec(
        name="remote",
        raw={"url": "https://mcp.example/mcp"},
        transport="http",
        url="https://mcp.example/mcp",
    )
    auth = build_http_auth(spec, oauth=True, store=InMemoryOAuthStore())
    settings = auth._app._config.server_settings
    assert settings == {}
    assert type(auth._app._config.steps).__name__ == "OAuthSteps"


@pytest.mark.asyncio
async def test_client_id_binds_to_discovered_issuer_not_mcp_url(monkeypatch) -> None:
    as_httpd, _as_handler, as_origin = _serve()
    mcp_httpd, mcp_handler, mcp_origin = _serve()
    mcp_url = f"{mcp_origin}/mcp"
    prm = {
        "resource": mcp_url,
        "authorization_servers": [as_origin],
    }
    as_metadata = {
        "issuer": as_origin,
        "authorization_endpoint": f"{as_origin}/authorize",
        "token_endpoint": f"{as_origin}/token",
        "code_challenge_methods_supported": ["S256"],
        "response_types_supported": ["code"],
    }
    mcp_handler.routes = {
        "/mcp": (
            401,
            b"",
            {"WWW-Authenticate": f'Bearer resource_metadata="{mcp_origin}/.well-known/oauth-protected-resource"'},
        ),
        "/.well-known/oauth-protected-resource": (200, json.dumps(prm).encode(), {}),
        "/.well-known/oauth-protected-resource/mcp": (200, json.dumps(prm).encode(), {}),
    }
    _as_handler.routes = {
        "/.well-known/oauth-authorization-server": (200, json.dumps(as_metadata).encode(), {}),
    }
    monkeypatch.setattr("mcptidy.upstream.assert_secure_keyring", lambda: None)
    spec = ServerSpec(name="remote", raw={"url": mcp_url}, transport="http", url=mcp_url)
    try:
        auth = build_http_auth(
            spec,
            oauth=True,
            client_id="pre-registered-client",
            redirect_port=_free_port(),
            store=InMemoryOAuthStore(),
            open_browser=False,
        )
        request = await auth.for_server(mcp_url).start_authorization()
        parsed = urlparse(request.url)
        query = parse_qs(parsed.query)
        assert parsed.scheme + "://" + parsed.netloc + parsed.path == f"{as_origin}/authorize"
        assert query.get("client_id") == ["pre-registered-client"]
        assert as_origin != mcp_url
    finally:
        mcp_httpd.shutdown()
        as_httpd.shutdown()

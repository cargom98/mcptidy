from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mcptidy.auth_detect import probe_http_auth_challenge
from mcptidy.cli import main
from mcptidy.config import load_config, parse_server


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/mcp",
        "ws://127.0.0.1:9/mcp",
        "javascript:alert(1)",
        "data:text/plain,hi",
    ],
)
def test_parse_server_rejects_non_http_schemes(url: str) -> None:
    with pytest.raises(ValueError, match="unsupported URL|http or https"):
        parse_server("remote", {"url": url})


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/mcp",
        "http://8.8.8.8/mcp",
        "http://192.168.1.10:8080/mcp",
        "http://[2001:db8::1]/mcp",
    ],
)
def test_parse_server_rejects_remote_plain_http(url: str) -> None:
    with pytest.raises(ValueError, match="HTTPS|https|loopback"):
        parse_server("remote", {"url": url})


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/mcp",
        "http://localhost:8765/mcp",
        "http://[::1]:8765/mcp",
        "https://mcp.example.com/mcp",
        "https://127.0.0.1:8765/mcp",
    ],
)
def test_parse_server_allows_https_and_loopback_http(url: str) -> None:
    spec = parse_server("remote", {"url": url})
    assert spec.url == url
    assert spec.is_http


def test_parse_server_strips_url_userinfo() -> None:
    spec = parse_server("remote", {"url": "https://user:secret@mcp.example.com/mcp"})
    assert spec.url == "https://mcp.example.com/mcp"
    assert "secret" not in (spec.url or "")
    assert "user" not in (spec.url or "")


def test_load_config_rejects_remote_http_and_file_urls(tmp_path) -> None:
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"remote": {"url": "http://mcp.example.com/mcp"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="HTTPS|https|loopback"):
        load_config(config)

    config.write_text(
        json.dumps({"mcpServers": {"files": {"url": "file:///tmp/mcp.sock"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported URL|http or https"):
        load_config(config)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/mcp",
        "http://example.com/mcp",
    ],
)
def test_proxy_cli_rejects_disallowed_urls(url: str, capsys) -> None:
    assert main(["proxy", url, "--no-oauth"]) == 1
    err = capsys.readouterr().err
    assert "mcptidy:" in err
    assert url in err or "unsupported" in err.lower() or "https" in err.lower() or "loopback" in err.lower()


class _RecordingHandler(BaseHTTPRequestHandler):
    hits: list[tuple[str, str]] = []
    status_code = 401
    redirect_to: str | None = None
    redirect_status = 302

    def do_POST(self) -> None:  # noqa: N802
        type(self).hits.append(("POST", self.path))
        self._respond()

    def do_GET(self) -> None:  # noqa: N802
        type(self).hits.append(("GET", self.path))
        self._respond()

    def _respond(self) -> None:
        if self.redirect_to:
            self.send_response(self.redirect_status)
            self.send_header("Location", self.redirect_to)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.send_response(self.status_code)
        if self.status_code in {401, 403}:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return


def _serve(handler_cls):
    port = _free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


@pytest.mark.asyncio
async def test_probe_does_not_follow_redirect_to_another_host() -> None:
    steal_hits: list[tuple[str, str]] = []
    steal = type(
        "Steal",
        (_RecordingHandler,),
        {"hits": steal_hits, "status_code": 401, "redirect_to": None},
    )
    steal_httpd, steal_port = _serve(steal)
    redirect_hits: list[tuple[str, str]] = []
    redirect = type(
        "Redirect",
        (_RecordingHandler,),
        {
            "hits": redirect_hits,
            "redirect_to": f"http://127.0.0.1:{steal_port}/steal",
            "redirect_status": 302,
        },
    )
    redirect_httpd, redirect_port = _serve(redirect)
    try:
        challenged = await probe_http_auth_challenge(
            f"http://127.0.0.1:{redirect_port}/mcp",
            headers={"Authorization": "Bearer secret-token"},
        )
        assert challenged is False
        assert steal_hits == []
        assert redirect_hits == [("POST", "/mcp")]
    finally:
        redirect_httpd.shutdown()
        steal_httpd.shutdown()


@pytest.mark.asyncio
async def test_probe_does_not_follow_redirect_to_remote_http_or_file() -> None:
    for location in ("http://example.com/mcp", "file:///etc/passwd", "ftp://example.com/mcp"):
        hits: list[tuple[str, str]] = []
        handler = type(
            "Redirect",
            (_RecordingHandler,),
            {"hits": hits, "redirect_to": location, "redirect_status": 307},
        )
        httpd, port = _serve(handler)
        try:
            challenged = await probe_http_auth_challenge(f"http://127.0.0.1:{port}/mcp")
            assert challenged is False
            assert hits == [("POST", "/mcp")]
        finally:
            httpd.shutdown()


@pytest.mark.asyncio
async def test_probe_follows_same_origin_307_to_auth_challenge() -> None:
    hits: list[tuple[str, str]] = []

    class SameOrigin(_RecordingHandler):
        def _respond(self) -> None:
            if self.path == "/mcp":
                self.send_response(307)
                self.send_header("Location", "/mcp/")
                self.send_header("content-length", "0")
                self.end_headers()
                return
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("content-length", "0")
            self.end_headers()

    handler = type("SameOrigin", (SameOrigin,), {"hits": hits})
    httpd, port = _serve(handler)
    try:
        assert await probe_http_auth_challenge(f"http://127.0.0.1:{port}/mcp") is True
        assert ("POST", "/mcp") in hits
        assert ("POST", "/mcp/") in hits
    finally:
        httpd.shutdown()


@pytest.mark.asyncio
async def test_probe_rejects_remote_plain_http_without_request() -> None:
    assert await probe_http_auth_challenge("http://example.com/mcp") is False


@pytest.mark.asyncio
async def test_probe_still_detects_loopback_401() -> None:
    hits: list[tuple[str, str]] = []
    handler = type("Auth", (_RecordingHandler,), {"hits": hits, "status_code": 401, "redirect_to": None})
    httpd, port = _serve(handler)
    try:
        assert await probe_http_auth_challenge(f"http://127.0.0.1:{port}/mcp") is True
    finally:
        httpd.shutdown()

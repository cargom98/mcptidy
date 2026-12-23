from __future__ import annotations

import socket
import subprocess
import time
from pathlib import Path

import pytest

from mcptidy.config import parse_server
from mcptidy.upstream import fetch_server_tools, preferred_http_transport


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            try:
                sock.connect(("127.0.0.1", port))
                return
            except OSError:
                time.sleep(0.1)
    raise RuntimeError(f"server on port {port} did not start")


def _start_mock(python_cmd: str, port: int, *, sse: bool) -> subprocess.Popen:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    flag = "--sse" if sse else "--http"
    proc = subprocess.Popen(
        [python_cmd, str(script), "--count", "4", "--prefix", "legacy", flag, "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_port(port)
    return proc


def test_preferred_http_transport_honors_sse_type() -> None:
    sse = parse_server("legacy", {"url": "http://127.0.0.1:8765/sse", "type": "sse"})
    http = parse_server("modern", {"url": "http://127.0.0.1:8765/mcp"})
    assert sse.transport == "sse"
    assert preferred_http_transport(sse) == "sse"
    assert preferred_http_transport(http) == "streamable-http"


@pytest.mark.asyncio
async def test_sse_marked_server_lists_tools(python_cmd) -> None:
    port = _free_port()
    proc = _start_mock(python_cmd, port, sse=True)
    try:
        spec = parse_server("legacy", {"url": f"http://127.0.0.1:{port}/sse", "type": "sse"})
        indexed, _raw = await fetch_server_tools(spec, timeout=15, oauth=False)
        names = {tool.name for tool in indexed}
        assert "legacy_getUserProfile" in names
        assert "legacy_delete_invoice" in names
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.asyncio
async def test_streamable_http_falls_back_to_legacy_sse(python_cmd) -> None:
    port = _free_port()
    proc = _start_mock(python_cmd, port, sse=True)
    try:
        spec = parse_server("legacy", {"url": f"http://127.0.0.1:{port}/sse"})
        assert spec.transport == "http"
        indexed, _raw = await fetch_server_tools(spec, timeout=15, oauth=False)
        names = {tool.name for tool in indexed}
        assert "legacy_getUserProfile" in names
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.asyncio
async def test_sse_type_falls_back_to_streamable_http(python_cmd) -> None:
    port = _free_port()
    proc = _start_mock(python_cmd, port, sse=False)
    try:
        spec = parse_server("modern", {"url": f"http://127.0.0.1:{port}/mcp", "type": "sse"})
        indexed, _raw = await fetch_server_tools(spec, timeout=15, oauth=False)
        names = {tool.name for tool in indexed}
        assert "legacy_getUserProfile" in names
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

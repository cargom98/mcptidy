from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from mcp import Client
from tests.helpers import result_is_error, result_text

from mcptidy import __version__
from mcptidy.config import load_config
from mcptidy.paths import profile_path
from mcptidy.runtime import ProxyRuntime, build_mcp_server, selection_from_profile, servers_from_profile
from mcptidy.secrets import is_keychain_ref, secret_account
from mcptidy.setup import LocalSetupServer, SetupSession

DUMMY_STDIO = "dummy-stdio-gateway-key-VALUE-aa11"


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


def _install_keyring(monkeypatch, backend) -> None:
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    monkeypatch.setattr("keyring.get_password", backend.get_password)
    monkeypatch.setattr("keyring.set_password", backend.set_password)
    monkeypatch.setattr("keyring.delete_password", backend.delete_password)


@pytest.fixture
def memory_keyring(monkeypatch):
    backend = MemoryKeyring()
    _install_keyring(monkeypatch, backend)
    return backend


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _stdio(python_cmd: str, count: int = 4, prefix: str = "plain") -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


def _launcher_stdio(python_cmd: str, inner: dict) -> dict:
    launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
    return {
        "command": python_cmd,
        "args": [
            str(launcher),
            "fastmcp-apikey-oauth",
            "stdio",
            "--env-var",
            "EXAMPLE_API_KEY",
            "--service",
            "firecrawl",
            "--",
            inner["command"],
            *inner["args"],
        ],
    }


def _home_texts(home: Path) -> str:
    chunks = []
    for path in home.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def _http_exchange(
    port: int,
    path: str,
    host: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    extra_headers: list[str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    header_lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
    if extra_headers:
        header_lines.extend(extra_headers)
    if body is not None:
        header_lines.append("Content-Type: application/json")
        header_lines.append(f"Content-Length: {len(body)}")
    request = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + (body or b"")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    header_blob, _, resp_body = raw.partition(b"\r\n\r\n")
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
    return status, headers, resp_body


def _start_setup(config_path: Path, *, profile: str = "default", timeout: float = 15.0) -> tuple[LocalSetupServer, int]:
    session = SetupSession(load_config(config_path), profile=profile, timeout=timeout, open_browser=False)
    httpd = LocalSetupServer(session, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.thread = thread  # type: ignore[attr-defined]
    return httpd, int(httpd.server_address[1])


def _stop_setup(httpd: LocalSetupServer) -> None:
    httpd.shutdown()
    httpd.server_close()
    thread = getattr(httpd, "thread", None)
    if thread is not None:
        thread.join(timeout=2)


def _get_json(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _post_json(port: int, path: str, payload: dict, csrf: str) -> dict:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _tool_names(server: dict) -> list[str]:
    return [str(item["name"]) for item in server.get("tools") or []]


async def _serve_runtime(profile: str) -> ProxyRuntime:
    selection = selection_from_profile(profile)
    runtime = ProxyRuntime(
        servers_from_profile(profile),
        mode="bm25",
        oauth=True,
        require_search=False,
        enabled_tools=selection.enabled_tools,
        disabled_tools=selection.disabled_tools,
    )
    await runtime.start()
    return runtime


def test_connect_lists_real_tools_for_selection(tmp_path, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"plain": _stdio(python_cmd, 4, "plain")}})
    httpd, port = _start_setup(config)
    try:
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode("utf-8")
        assert "innerHTML" not in html
        listed = _get_json(port, "/api/servers")
        result = _post_json(port, "/api/connect", {"server": "plain"}, listed["csrf_token"])
        assert result["status"] == "connected"
        names = _tool_names(result)
        assert "plain_getUserProfile" in names
        assert "plain_delete_invoice" in names
        assert result["tool_count"] == len(names)
        assert result["tool_count"] < 15
        again = _get_json(port, "/api/servers")
        row = again["servers"][0]
        assert "plain_delete_invoice" in _tool_names(row)
        assert row["enabled"] is True
        assert all(item["enabled"] is True for item in row["tools"])
    finally:
        _stop_setup(httpd)


def test_selection_survives_setup_restart(tmp_path, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "alpha": _stdio(python_cmd, 4, "alpha"),
                "beta": _stdio(python_cmd, 4, "beta"),
            }
        },
    )
    httpd, port = _start_setup(config, profile="sel-restart")
    try:
        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        _post_json(port, "/api/connect", {"server": "alpha"}, csrf)
        _post_json(port, "/api/connect", {"server": "beta"}, csrf)
        saved = _post_json(
            port,
            "/api/selection",
            {
                "enabled_servers": ["alpha"],
                "enabled_tools": {"alpha": ["alpha_getUserProfile"]},
            },
            csrf,
        )
        assert saved["enabled_servers"] == ["alpha"]
        assert saved["enabled_tools"]["alpha"] == ["alpha_getUserProfile"]
        profile = json.loads(profile_path("sel-restart").read_text(encoding="utf-8"))
        assert profile["enabled_servers"] == ["alpha"]
        assert profile["enabled_tools"]["alpha"] == ["alpha_getUserProfile"]
        blob = json.dumps(profile)
        assert DUMMY_STDIO not in blob
    finally:
        _stop_setup(httpd)

    httpd, port = _start_setup(config, profile="sel-restart")
    try:
        listed = _get_json(port, "/api/servers")
        by_name = {item["name"]: item for item in listed["servers"]}
        assert by_name["alpha"]["enabled"] is True
        assert by_name["beta"]["enabled"] is False
        alpha_tools = {item["name"]: item["enabled"] for item in by_name["alpha"]["tools"]}
        assert alpha_tools["alpha_getUserProfile"] is True
        assert alpha_tools["alpha_delete_invoice"] is False
        assert listed["enabled_servers"] == ["alpha"]
        assert listed["enabled_tools"]["alpha"] == ["alpha_getUserProfile"]
    finally:
        _stop_setup(httpd)


def test_selection_and_wrap_reject_cross_site_and_foreign_host(tmp_path, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"plain": _stdio(python_cmd)}})
    httpd, port = _start_setup(config)
    try:
        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        _post_json(port, "/api/connect", {"server": "plain"}, csrf)
        body = json.dumps({"enabled_servers": ["plain"], "enabled_tools": {"plain": ["plain_delete_invoice"]}}).encode(
            "utf-8"
        )
        for path in ("/api/selection", "/api/wrap"):
            missing_status, _, missing_body = _http_exchange(
                port,
                path,
                f"127.0.0.1:{port}",
                method="POST",
                body=body if path == "/api/selection" else b"{}",
            )
            assert missing_status == 403, path
            assert b"cross-site request rejected" in missing_body

            origin_status, _, origin_body = _http_exchange(
                port,
                path,
                f"127.0.0.1:{port}",
                method="POST",
                body=body if path == "/api/selection" else b"{}",
                extra_headers=[
                    f"X-CSRF-Token: {csrf}",
                    "Origin: http://evil.example",
                    "Sec-Fetch-Site: cross-site",
                ],
            )
            assert origin_status == 403, path
            assert b"cross-site request rejected" in origin_body

        foreign_status, _, foreign_body = _http_exchange(port, "/api/servers", f"evil.example:{port}")
        assert foreign_status == 400
        assert b"invalid host" in foreign_body
        assert httpd.server_address[0] == "127.0.0.1"
    finally:
        _stop_setup(httpd)


@pytest.mark.asyncio
async def test_setup_wraps_small_enabled_server_and_hides_disabled_tool(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "tiny": _stdio(python_cmd, 4, "tiny"),
                "other": _stdio(python_cmd, 4, "other"),
            }
        },
    )
    httpd, port = _start_setup(config, profile="small-wrap")
    try:
        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        tiny = _post_json(port, "/api/connect", {"server": "tiny"}, csrf)
        other = _post_json(port, "/api/connect", {"server": "other"}, csrf)
        assert tiny["tool_count"] < 15
        assert other["tool_count"] < 15
        _post_json(
            port,
            "/api/selection",
            {
                "enabled_servers": ["tiny"],
                "enabled_tools": {"tiny": ["tiny_getUserProfile"]},
            },
            csrf,
        )
        wrapped = _post_json(port, "/api/wrap", {}, csrf)
        assert wrapped["wrapped"] == ["tiny"]
        assert "tiny_getUserProfile" in json.dumps(wrapped)
    finally:
        _stop_setup(httpd)

    rewritten = json.loads(config.read_text(encoding="utf-8"))
    assert list(rewritten["mcpServers"]) == ["mcptidy"]
    assert rewritten["mcpServers"]["mcptidy"]["args"][0] == f"mcptidy=={__version__}"
    profile = json.loads(profile_path("small-wrap").read_text(encoding="utf-8"))
    assert "tiny" in profile["wrapped_servers"]
    assert "other" not in profile["wrapped_servers"]
    assert profile["enabled_servers"] == ["tiny"]
    assert profile["enabled_tools"]["tiny"] == ["tiny_getUserProfile"]
    blob = json.dumps(profile)
    assert DUMMY_STDIO not in blob
    home_blob = _home_texts(mcptidy_home)
    assert DUMMY_STDIO not in home_blob
    assert list(mcptidy_home.rglob("tokens.json")) == []

    runtime = await _serve_runtime("small-wrap")
    try:
        async with Client(build_mcp_server(runtime)) as client:
            listed_tools = await client.list_tools()
            assert sorted(tool.name for tool in listed_tools.tools) == ["call_tool", "search_tools"]
        listed_tiny = await runtime.search_tools(query="", server="tiny", limit=10)
        assert "tiny/tiny_getUserProfile" in listed_tiny
        assert "tiny_delete_invoice" not in listed_tiny
        keyword = await runtime.search_tools(query="delete invoice", limit=10)
        assert "tiny_delete_invoice" not in keyword
        refused = await runtime.call_tool("tiny/tiny_delete_invoice", {"invoice_id": "inv_1"})
        assert "disabled" in result_text(refused).lower()
        assert result_is_error(refused) is True
        allowed = await runtime.call_tool("tiny/tiny_getUserProfile", {"user_id": "u1"})
        assert "profile:u1" in result_text(allowed)
        assert result_is_error(allowed) is False
        missing_server = await runtime.search_tools(query="", server="other")
        assert "Unknown server" in missing_server
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_setup_wrap_profile_stores_keychain_refs_only(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    script = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "keyed": _launcher_stdio(
                    python_cmd,
                    {
                        "command": python_cmd,
                        "args": [str(script), "--count", "4", "--prefix", "keyed"],
                    },
                )
            }
        },
    )
    httpd, port = _start_setup(config, profile="sel-key")
    try:
        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        needed = _post_json(port, "/api/connect", {"server": "keyed"}, csrf)
        assert needed["needs_key"] is True
        saved = _post_json(
            port,
            "/api/key",
            {"server": "keyed", "keys": {"EXAMPLE_API_KEY": DUMMY_STDIO}},
            csrf,
        )
        assert saved["status"] == "connected"
        assert "keyed_delete_invoice" in _tool_names(saved)
        assert DUMMY_STDIO not in json.dumps(saved)
        _post_json(
            port,
            "/api/selection",
            {
                "enabled_servers": ["keyed"],
                "enabled_tools": {"keyed": ["keyed_getUserProfile"]},
            },
            csrf,
        )
        wrapped = _post_json(port, "/api/wrap", {}, csrf)
        assert wrapped["wrapped"] == ["keyed"]
        assert DUMMY_STDIO not in json.dumps(wrapped)
        assert listed["fastmcp_apikey_oauth_keys_reused"] is False
        assert "not reused" in listed["limitation"]
    finally:
        _stop_setup(httpd)

    profile_text = profile_path("sel-key").read_text(encoding="utf-8")
    profile = json.loads(profile_text)
    assert DUMMY_STDIO not in profile_text
    env = profile["wrapped_servers"]["keyed"]["env"]
    assert is_keychain_ref(env["EXAMPLE_API_KEY"])
    account = secret_account("sel-key", "keyed", "env", "EXAMPLE_API_KEY")
    assert memory_keyring.get_password("mcptidy", account) == DUMMY_STDIO
    home_blob = _home_texts(mcptidy_home)
    assert DUMMY_STDIO not in home_blob
    rewritten = config.read_text(encoding="utf-8")
    assert DUMMY_STDIO not in rewritten
    assert list(json.loads(rewritten)["mcpServers"]) == ["mcptidy"]
    assert list(mcptidy_home.rglob("tokens.json")) == []

    runtime = await _serve_runtime("sel-key")
    try:
        refused = await runtime.call_tool("keyed/keyed_delete_invoice", {"invoice_id": "inv_2"})
        assert "disabled" in result_text(refused).lower()
        assert result_is_error(refused) is True
        allowed = await runtime.call_tool("keyed/keyed_getUserProfile", {"user_id": "u9"})
        assert "profile:u9" in result_text(allowed)
    finally:
        await runtime.aclose()


def test_setup_wrap_requires_saved_selection(tmp_path, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"plain": _stdio(python_cmd)}})
    httpd, port = _start_setup(config, profile="need-sel")
    try:
        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        _post_json(port, "/api/connect", {"server": "plain"}, csrf)
        with pytest.raises(urllib.error.HTTPError) as caught:
            _post_json(port, "/api/wrap", {}, csrf)
        assert caught.value.code == 400
        body = json.loads(caught.value.read().decode("utf-8"))
        assert "selection" in body["error"].lower()
        assert "plain" in json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
    finally:
        _stop_setup(httpd)

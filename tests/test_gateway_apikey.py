from __future__ import annotations

import json
import socket
import subprocess
import time
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring as FailKeyring
from mcp import Client
from tests.helpers import result_text

from mcptidy.keychain import KeychainUnavailable
from mcptidy.paths import profile_path
from mcptidy.runtime import ProxyRuntime, build_mcp_server, servers_from_profile
from mcptidy.secrets import is_keychain_ref, resolve_server_secrets, secret_account
from mcptidy.wrap import wrap_config

DUMMY_STDIO = "dummy-stdio-gateway-key-VALUE-aa11"
DUMMY_HTTP = "dummy-http-gateway-key-VALUE-bb22"
DUMMY_LAUNCHER = DUMMY_STDIO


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


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _home_texts(home: Path) -> str:
    chunks = []
    for path in home.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def _assert_no_plaintext(home: Path, *values: str) -> None:
    blob = _home_texts(home)
    for value in values:
        assert value not in blob
    assert list(home.rglob("tokens.json")) == []


async def _serve_runtime(profile: str) -> ProxyRuntime:
    runtime = ProxyRuntime(
        servers_from_profile(profile),
        mode="bm25",
        oauth=True,
        require_search=True,
    )
    await runtime.start()
    return runtime


@pytest.mark.asyncio
async def test_stdio_api_key_from_keychain_works_through_gateway(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    script = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "keyed": {
                "command": python_cmd,
                "args": [str(script), "--count", "18", "--prefix", "keyed"],
                "env": {"EXAMPLE_API_KEY": DUMMY_STDIO, "LOG_LEVEL": "info"},
            }
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="stdio-key",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"keyed": 20},
    )
    profile = json.loads(profile_path("stdio-key").read_text(encoding="utf-8"))
    assert is_keychain_ref(profile["wrapped_servers"]["keyed"]["env"]["EXAMPLE_API_KEY"])
    assert profile["wrapped_servers"]["keyed"]["auth"]["kind"] == "api_key"
    _assert_no_plaintext(mcptidy_home, DUMMY_STDIO)
    runtime = await _serve_runtime("stdio-key")
    try:
        async with Client(build_mcp_server(runtime)) as client:
            listed = await client.list_tools()
            assert sorted(tool.name for tool in listed.tools) == ["call_tool", "search_tools"]
        assert "keyed" in runtime.format_instructions()
        assert "connected" in runtime.server_status_label("keyed")
        search = await runtime.search_tools(query="delete invoice", server="keyed")
        assert "keyed_delete_invoice" in search
        called = await runtime.call_tool("keyed/keyed_delete_invoice", {"invoice_id": "inv_9"})
        assert "deleted:inv_9" in result_text(called)
        _assert_no_plaintext(mcptidy_home, DUMMY_STDIO)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_http_api_key_from_keychain_works_through_gateway(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    port = _free_port()
    script = Path(__file__).resolve().parent / "mock_apikey_http_server.py"
    proc = subprocess.Popen(
        [
            python_cmd,
            str(script),
            "--count",
            "18",
            "--prefix",
            "local",
            "--port",
            str(port),
            "--header",
            "Authorization",
            "--expect",
            f"Bearer {DUMMY_HTTP}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_port(port)
        config = tmp_path / "mcp.json"
        _write_config(
            config,
            {
                "local": {
                    "url": f"http://127.0.0.1:{port}/mcp",
                    "headers": {"Authorization": f"Bearer {DUMMY_HTTP}"},
                }
            },
        )
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="http-key",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={"local": 20},
        )
        profile = json.loads(profile_path("http-key").read_text(encoding="utf-8"))
        assert is_keychain_ref(profile["wrapped_servers"]["local"]["headers"]["Authorization"])
        _assert_no_plaintext(mcptidy_home, DUMMY_HTTP)
        runtime = await _serve_runtime("http-key")
        try:
            async with Client(build_mcp_server(runtime)) as client:
                listed = await client.list_tools()
                assert sorted(tool.name for tool in listed.tools) == ["call_tool", "search_tools"]
            assert "connected" in runtime.server_status_label("local")
            search = await runtime.search_tools(query="getUserProfile", server="local")
            assert "local_getUserProfile" in search
            called = await runtime.call_tool("local/local_getUserProfile", {"user_id": "u7"})
            assert "profile:u7" in result_text(called)
            _assert_no_plaintext(mcptidy_home, DUMMY_HTTP)
        finally:
            await runtime.aclose()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.asyncio
async def test_launcher_http_injects_header_from_keychain(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    port = _free_port()
    script = Path(__file__).resolve().parent / "mock_apikey_http_server.py"
    proc = subprocess.Popen(
        [
            python_cmd,
            str(script),
            "--count",
            "18",
            "--prefix",
            "proxy",
            "--port",
            str(port),
            "--header",
            "Authorization",
            "--expect",
            f"Bearer {DUMMY_HTTP}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_port(port)
        launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
        config = tmp_path / "mcp.json"
        _write_config(
            config,
            {
                "catalog": {
                    "command": python_cmd,
                    "args": [
                        str(launcher),
                        "fastmcp-apikey-oauth",
                        "proxy",
                        f"http://127.0.0.1:{port}/mcp",
                        "--header",
                        "Authorization",
                        "--service",
                        "catalog",
                    ],
                }
            },
        )
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="http-launch",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={"catalog": 20},
        )
        profile = json.loads(profile_path("http-launch").read_text(encoding="utf-8"))
        wrapped = profile["wrapped_servers"]["catalog"]
        assert wrapped["url"] == f"http://127.0.0.1:{port}/mcp"
        assert is_keychain_ref(wrapped["headers"]["Authorization"])
        assert wrapped["auth"]["credentials"][0]["prefix"] == "Bearer"
        account = secret_account("http-launch", "catalog", "headers", "Authorization")
        memory_keyring.set_password("mcptidy", account, DUMMY_HTTP)
        runtime = await _serve_runtime("http-launch")
        try:
            assert "connected" in runtime.server_status_label("catalog")
            search = await runtime.search_tools(query="getUserProfile", server="catalog")
            assert "proxy_getUserProfile" in search
            called = await runtime.call_tool("catalog/proxy_getUserProfile", {"user_id": "u3"})
            assert "profile:u3" in result_text(called)
            _assert_no_plaintext(mcptidy_home, DUMMY_HTTP)
        finally:
            await runtime.aclose()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.asyncio
async def test_https_api_key_header_is_resolved_from_keychain(memory_keyring):
    raw = {
        "url": "https://mcp.example.com/mcp",
        "headers": {"X-API-Key": "mcptidy-keychain:mcptidy:apikey:remote:remote:headers:X-API-Key"},
        "auth": {
            "kind": "api_key",
            "service": "mcptidy",
            "credentials": [
                {
                    "inject": "header",
                    "name": "X-API-Key",
                    "ref": "mcptidy-keychain:mcptidy:apikey:remote:remote:headers:X-API-Key",
                    "service": "mcptidy",
                }
            ],
        },
    }
    memory_keyring.set_password("mcptidy", "apikey:remote:remote:headers:X-API-Key", DUMMY_HTTP)
    resolved = resolve_server_secrets(raw)
    assert resolved["headers"]["X-API-Key"] == DUMMY_HTTP
    assert DUMMY_HTTP not in json.dumps(raw)


@pytest.mark.asyncio
async def test_launcher_stdio_injects_mcptidy_keychain_ref(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    inner = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "firecrawl": {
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
                    python_cmd,
                    str(inner),
                    "--count",
                    "18",
                    "--prefix",
                    "launch",
                ],
            }
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="launch-key",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"firecrawl": 20},
    )
    profile = json.loads(profile_path("launch-key").read_text(encoding="utf-8"))
    wrapped = profile["wrapped_servers"]["firecrawl"]
    assert "fastmcp-apikey-oauth" not in wrapped.get("args", [])
    assert is_keychain_ref(wrapped["env"]["EXAMPLE_API_KEY"])
    assert wrapped["auth"]["kind"] == "api_key"
    account = secret_account("launch-key", "firecrawl", "env", "EXAMPLE_API_KEY")
    memory_keyring.set_password("mcptidy", account, DUMMY_LAUNCHER)
    runtime = await _serve_runtime("launch-key")
    try:
        assert "connected" in runtime.server_status_label("firecrawl")
        search = await runtime.search_tools(query="delete invoice", server="firecrawl")
        assert "launch_delete_invoice" in search
        _assert_no_plaintext(mcptidy_home, DUMMY_LAUNCHER)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_missing_key_fails_closed_and_writes_no_file(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    script = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "keyed": {
                "command": python_cmd,
                "args": [str(script), "--count", "18", "--prefix", "keyed"],
                "env": {"EXAMPLE_API_KEY": DUMMY_STDIO},
            },
            "plain": {
                "command": python_cmd,
                "args": [
                    str(Path(__file__).resolve().parent / "mock_stdio_server.py"),
                    "--count",
                    "4",
                    "--prefix",
                    "plain",
                ],
            },
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="missing-key",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"keyed": 20, "plain": 6},
    )
    account = secret_account("missing-key", "keyed", "env", "EXAMPLE_API_KEY")
    memory_keyring.delete_password("mcptidy", account)
    runtime = await _serve_runtime("missing-key")
    try:
        assert "keyed" in runtime.errors
        assert "OS keychain has no secret" in runtime.errors["keyed"]
        assert "plaintext secret file" in runtime.errors["keyed"]
        assert "unavailable" in runtime.server_status_label("keyed")
        assert "connected" in runtime.server_status_label("plain")
        async with Client(build_mcp_server(runtime)) as client:
            listed = await client.list_tools()
            assert sorted(tool.name for tool in listed.tools) == ["call_tool", "search_tools"]
        _assert_no_plaintext(mcptidy_home, DUMMY_STDIO)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_missing_keychain_fails_closed_and_writes_no_file(
    tmp_path, mcptidy_home, python_cmd, monkeypatch, memory_keyring
):
    script = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "keyed": {
                "command": python_cmd,
                "args": [str(script), "--count", "18", "--prefix", "keyed"],
                "env": {"EXAMPLE_API_KEY": DUMMY_STDIO},
            }
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="missing-chain",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"keyed": 20},
    )
    before = _home_texts(mcptidy_home)
    _install_keyring(monkeypatch, FailKeyring())
    runtime = await _serve_runtime("missing-chain")
    try:
        assert "keyed" in runtime.errors
        assert "OS keychain is unavailable" in runtime.errors["keyed"]
        assert "plaintext file" in runtime.errors["keyed"]
        async with Client(build_mcp_server(runtime)) as client:
            listed = await client.list_tools()
            assert sorted(tool.name for tool in listed.tools) == ["call_tool", "search_tools"]
        after = _home_texts(mcptidy_home)
        assert DUMMY_STDIO not in after
        assert list(mcptidy_home.rglob("tokens.json")) == []
        assert "mcptidy-keychain:" in before
    finally:
        await runtime.aclose()


def test_missing_key_resolve_raises_without_writing(tmp_path, memory_keyring):
    raw = {"command": "unused", "env": {"API_KEY": "mcptidy-keychain:mcptidy:apikey:missing"}}
    with pytest.raises(Exception, match="no secret"):
        resolve_server_secrets(raw)
    assert list(tmp_path.rglob("tokens.json")) == []


def test_fastmcp_apikey_oauth_has_no_supported_key_reader():
    from mcptidy.secrets import supported_fastmcp_apikey_oauth_reader

    assert supported_fastmcp_apikey_oauth_reader() is None
    import sys

    assert "fastmcp_apikey_oauth.keychain" not in sys.modules


def test_missing_keychain_resolve_raises_without_writing(tmp_path, monkeypatch):
    _install_keyring(monkeypatch, FailKeyring())
    raw = {"command": "unused", "env": {"API_KEY": "mcptidy-keychain:mcptidy:apikey:missing"}}
    with pytest.raises(KeychainUnavailable, match="plaintext file"):
        resolve_server_secrets(raw)
    assert list(tmp_path.rglob("tokens.json")) == []

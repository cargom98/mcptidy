from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring as FailKeyring

from mcptidy.cli import main
from mcptidy.config import load_config
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.secrets import secret_account
from mcptidy.setup import LocalSetupServer, SetupSession, classify_auth_from_config

DUMMY_STDIO = "dummy-stdio-gateway-key-VALUE-aa11"
DUMMY_HTTP = "dummy-http-gateway-key-VALUE-bb22"
DUMMY_OAUTH = "dummy-oauth-token-VALUE-cc33"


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


def _post_json(port: int, path: str, payload: dict, csrf: str, extra_headers: dict[str, str] | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-CSRF-Token": csrf}
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


@pytest.mark.parametrize(
    "payload",
    [
        {"mcpServers": {"plain": {"command": "npx", "args": ["server"]}}},
        {"servers": {"plain": {"command": "npx", "args": ["server"]}}},
        {"mcp_servers": {"plain": {"command": "npx", "args": ["server"]}}},
        {"mcp": {"servers": {"plain": {"command": "npx", "args": ["server"]}}}},
    ],
)
def test_setup_lists_servers_from_each_config_shape(tmp_path, memory_keyring, payload):
    config = tmp_path / "mcp.json"
    _write(config, payload)
    httpd, port = _start_setup(config)
    try:
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode("utf-8")
        assert "mcptidy setup" in html
        assert "innerHTML" not in html
        assert "{{CSRF_TOKEN}}" not in html
        assert 'opts.headers = Object.assign({ "X-CSRF-Token": csrf }' in html
        data = _get_json(port, "/api/servers")
        names = [item["name"] for item in data["servers"]]
        assert names == ["plain"]
        assert data["servers"][0]["auth"] == "none"
        assert data["servers"][0]["transport"] == "stdio"
        blob = json.dumps(data)
        assert DUMMY_STDIO not in blob
    finally:
        _stop_setup(httpd)


def test_setup_lists_claude_project_servers_and_launcher(tmp_path, python_cmd, memory_keyring):
    inner = Path(__file__).resolve().parent / "mock_apikey_stdio_server.py"
    config = tmp_path / "claude.json"
    project = str(tmp_path / "workspace")
    _write(
        config,
        {
            "projects": {
                project: {
                    "mcpServers": {
                        "firecrawl": _launcher_stdio(
                            python_cmd,
                            {"command": python_cmd, "args": [str(inner), "--count", "4", "--prefix", "launch"]},
                        )
                    }
                }
            }
        },
    )
    httpd, port = _start_setup(config)
    try:
        data = _get_json(port, "/api/servers")
        assert [item["name"] for item in data["servers"]] == ["firecrawl"]
        row = data["servers"][0]
        assert row["auth"] == "api_key"
        assert row["launcher"] is True
        assert row["transport"] == "stdio"
        assert "fastmcp-apikey-oauth" not in json.dumps(row.get("command", ""))
        assert "EXAMPLE_API_KEY" in row["credential_fields"]
        assert data["fastmcp_apikey_oauth_keys_reused"] is False
        assert "not reused" in data["limitation"]
    finally:
        _stop_setup(httpd)


def test_setup_classifies_remote_by_auth_type(tmp_path, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "keyed": {
                    "httpUrl": "https://mcp.example.com/mcp",
                    "headers": {"X-API-Key": "placeholder-api-key-value"},
                },
                "plain": {"command": "npx", "args": ["server"]},
            }
        },
    )
    loaded = load_config(config)
    assert classify_auth_from_config(loaded.servers["keyed"]) == "api_key"
    assert classify_auth_from_config(loaded.servers["plain"]) == "none"
    httpd, port = _start_setup(config)
    try:
        data = _get_json(port, "/api/servers")
        by_name = {item["name"]: item for item in data["servers"]}
        assert by_name["keyed"]["transport"] == "http"
        assert by_name["keyed"]["auth"] == "api_key"
        assert by_name["plain"]["auth"] == "none"
        assert "placeholder-api-key-value" not in json.dumps(data)
        assert "remote" not in {item["auth"] for item in data["servers"]}
    finally:
        _stop_setup(httpd)


def test_setup_connects_no_auth_stdio(tmp_path, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"plain": _stdio(python_cmd)}})
    httpd, port = _start_setup(config)
    try:
        listed = _get_json(port, "/api/servers")
        result = _post_json(port, "/api/connect", {"server": "plain"}, listed["csrf_token"])
        assert result["status"] == "connected"
        assert result["auth"] == "none"
        assert result["tool_count"] >= 1
        again = _get_json(port, "/api/servers")
        assert again["servers"][0]["status"] == "connected"
    finally:
        _stop_setup(httpd)


def test_setup_api_key_page_stores_key_in_keychain(tmp_path, mcptidy_home, python_cmd, memory_keyring):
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
    httpd, port = _start_setup(config, profile="setup-key")
    try:
        listed = _get_json(port, "/api/servers")
        assert listed["servers"][0]["status"] == "disconnected"
        needed = _post_json(port, "/api/connect", {"server": "keyed"}, listed["csrf_token"])
        assert needed["needs_key"] is True
        assert needed["status"] == "needs_key"
        saved = _post_json(
            port,
            "/api/key",
            {"server": "keyed", "keys": {"EXAMPLE_API_KEY": DUMMY_STDIO}},
            listed["csrf_token"],
        )
        assert saved["status"] == "connected"
        assert DUMMY_STDIO not in json.dumps(saved)
        account = secret_account("setup-key", "keyed", "env", "EXAMPLE_API_KEY")
        assert memory_keyring.get_password("mcptidy", account) == DUMMY_STDIO
        blob = _home_texts(mcptidy_home)
        assert DUMMY_STDIO not in blob
        assert list(mcptidy_home.rglob("tokens.json")) == []
        listed_again = _get_json(port, "/api/servers")
        assert listed_again["servers"][0]["status"] == "connected"
        reused = _post_json(port, "/api/connect", {"server": "keyed"}, listed["csrf_token"])
        assert reused["status"] == "connected"
        assert DUMMY_STDIO not in json.dumps(reused)
    finally:
        _stop_setup(httpd)


def test_setup_reuses_saved_mcptidy_api_key(tmp_path, python_cmd, memory_keyring):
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
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    memory_keyring.set_password("mcptidy", account, DUMMY_STDIO)
    httpd, port = _start_setup(config)
    try:
        listed = _get_json(port, "/api/servers")
        assert listed["servers"][0]["status"] == "connected"
        result = _post_json(port, "/api/connect", {"server": "keyed"}, listed["csrf_token"])
        assert result["status"] == "connected"
        assert result.get("needs_key") is not True
    finally:
        _stop_setup(httpd)


def test_setup_http_api_key_connect(tmp_path, python_cmd, memory_keyring):
    port_http = _free_port()
    script = Path(__file__).resolve().parent / "mock_apikey_http_server.py"
    proc = subprocess.Popen(
        [
            python_cmd,
            str(script),
            "--count",
            "4",
            "--prefix",
            "local",
            "--port",
            str(port_http),
            "--header",
            "Authorization",
            "--expect",
            f"Bearer {DUMMY_HTTP}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_port(port_http)
        config = tmp_path / "mcp.json"
        launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
        _write(
            config,
            {
                "mcpServers": {
                    "catalog": {
                        "command": python_cmd,
                        "args": [
                            str(launcher),
                            "fastmcp-apikey-oauth",
                            "proxy",
                            f"http://127.0.0.1:{port_http}/mcp",
                            "--header",
                            "Authorization",
                        ],
                    }
                }
            },
        )
        httpd, port = _start_setup(config, profile="http-setup")
        try:
            listed = _get_json(port, "/api/servers")
            assert listed["servers"][0]["auth"] == "api_key"
            needed = _post_json(port, "/api/connect", {"server": "catalog"}, listed["csrf_token"])
            assert needed["needs_key"] is True
            saved = _post_json(
                port,
                "/api/key",
                {"server": "catalog", "key": DUMMY_HTTP},
                listed["csrf_token"],
            )
            assert saved["status"] == "connected"
            assert DUMMY_HTTP not in json.dumps(saved)
        finally:
            _stop_setup(httpd)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_setup_oauth_connect_and_saved_token_reuse(tmp_path, memory_keyring, monkeypatch):
    config = tmp_path / "mcp.json"
    url = "https://mcp.example.com/mcp"
    _write(config, {"mcpServers": {"remote": {"url": url}}})

    async def _challenge(url, timeout=3.0, headers=None):
        return True

    monkeypatch.setattr("mcptidy.setup.probe_http_auth_challenge", _challenge)
    oauth_calls: list[bool] = []

    async def _connect_and_list(self, spec, *, oauth, open_browser=None):
        oauth_calls.append(bool(oauth))
        if oauth:
            store = KeyringOAuthStore()
            await store.compare_and_set(
                "tokens",
                None,
                json.dumps({"access_token": DUMMY_OAUTH, "context": {"server_url": spec.url}}),
                None,
            )
            store.remember_target(spec.name, spec.url or "")
        return [type("Tool", (), {"name": f"oauth_tool_{index}", "description": "oauth"})() for index in range(3)]

    monkeypatch.setattr(SetupSession, "_connect_and_list", _connect_and_list)
    httpd, port = _start_setup(config)
    try:
        listed = _get_json(port, "/api/servers")
        assert listed["servers"][0]["auth"] == "oauth"
        assert listed["servers"][0]["transport"] == "http"
        assert listed["servers"][0]["status"] == "disconnected"
        result = _post_json(port, "/api/connect", {"server": "remote"}, listed["csrf_token"])
        assert result["status"] == "connected"
        assert oauth_calls == [True]
        assert DUMMY_OAUTH not in json.dumps(result)
        listed_again = _get_json(port, "/api/servers")
        assert listed_again["servers"][0]["status"] == "connected"
        oauth_calls.clear()
        reused = _post_json(port, "/api/connect", {"server": "remote"}, listed["csrf_token"])
        assert reused["status"] == "connected"
        assert oauth_calls == [True]
    finally:
        _stop_setup(httpd)


def test_setup_rejects_foreign_host_and_cross_site_post(tmp_path, memory_keyring):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"plain": {"command": "npx", "args": ["server"]}}})
    httpd, port = _start_setup(config)
    try:
        foreign = f"evil.example:{port}"
        for path in ("/", "/api/servers", "/api/secrets"):
            status, headers, body = _http_exchange(port, path, foreign)
            assert status == 400, path
            assert b"invalid host" in body
            assert b"plain" not in body
            assert headers.get("x-frame-options") == "DENY"

        listed = _get_json(port, "/api/servers")
        csrf = listed["csrf_token"]
        body = json.dumps({"server": "plain"}).encode("utf-8")
        missing_status, _, missing_body = _http_exchange(
            port,
            "/api/connect",
            f"127.0.0.1:{port}",
            method="POST",
            body=body,
        )
        assert missing_status == 403
        assert b"cross-site request rejected" in missing_body

        origin_status, _, origin_body = _http_exchange(
            port,
            "/api/connect",
            f"127.0.0.1:{port}",
            method="POST",
            body=body,
            extra_headers=[
                f"X-CSRF-Token: {csrf}",
                "Origin: http://evil.example",
                "Sec-Fetch-Site: cross-site",
            ],
        )
        assert origin_status == 403
        assert b"cross-site request rejected" in origin_body
        assert b"plain" not in origin_body
    finally:
        _stop_setup(httpd)


def test_setup_missing_keychain_fails_closed(tmp_path, mcptidy_home, monkeypatch, capsys):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "keyed": {
                    "command": "npx",
                    "args": ["server"],
                    "env": {"EXAMPLE_API_KEY": DUMMY_STDIO},
                }
            }
        },
    )
    _install_keyring(monkeypatch, FailKeyring())
    before = _home_texts(mcptidy_home)
    code = main(["setup", "--config", str(config), "--no-browser"])
    captured = capsys.readouterr()
    assert code == 1
    assert "OS keychain is unavailable" in captured.err
    assert "plaintext" in captured.err
    after = _home_texts(mcptidy_home)
    assert DUMMY_STDIO not in after
    assert DUMMY_STDIO not in before
    assert list(mcptidy_home.rglob("tokens.json")) == []
    assert list(tmp_path.rglob("tokens.json")) == []


def test_setup_secrets_list_update_delete_and_reject_cross_site(tmp_path, mcptidy_home, memory_keyring):
    from mcptidy.secrets import make_keychain_ref

    config = tmp_path / "mcp.json"
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    ref = make_keychain_ref(account)
    _write(
        config,
        {
            "mcpServers": {
                "keyed": {
                    "command": "npx",
                    "args": ["server"],
                    "env": {"EXAMPLE_API_KEY": ref},
                }
            }
        },
    )
    memory_keyring.set_password("mcptidy", account, DUMMY_STDIO)
    httpd, port = _start_setup(config)
    try:
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode("utf-8")
        assert "Stored secrets" in html
        assert "innerHTML" not in html
        listed = _get_json(port, "/api/secrets")
        blob = json.dumps(listed)
        assert DUMMY_STDIO not in blob
        assert any(item["ref"] == ref for item in listed["secrets"])
        csrf = _get_json(port, "/api/servers")["csrf_token"]

        missing_status, _, missing_body = _http_exchange(
            port,
            "/api/secrets/delete",
            f"127.0.0.1:{port}",
            method="POST",
            body=json.dumps({"ref": ref}).encode("utf-8"),
        )
        assert missing_status == 403
        assert b"cross-site request rejected" in missing_body
        assert memory_keyring.get_password("mcptidy", account) == DUMMY_STDIO

        updated = _post_json(
            port,
            "/api/secrets/update",
            {"ref": ref, "value": DUMMY_HTTP},
            csrf,
        )
        assert updated["updated"] is True
        assert DUMMY_STDIO not in json.dumps(updated)
        assert DUMMY_HTTP not in json.dumps(updated)
        assert memory_keyring.get_password("mcptidy", account) == DUMMY_HTTP

        refused = None
        try:
            _post_json(port, "/api/secrets/delete-all", {"confirm": "nope"}, csrf)
        except urllib.error.HTTPError as exc:
            refused = exc
        assert refused is not None
        assert refused.code == 400
        assert memory_keyring.get_password("mcptidy", account) == DUMMY_HTTP

        deleted = _post_json(port, "/api/secrets/delete", {"ref": ref}, csrf)
        assert deleted["deleted"] is True
        assert DUMMY_HTTP not in json.dumps(deleted)
        assert memory_keyring.get_password("mcptidy", account) is None
        assert DUMMY_HTTP not in _home_texts(mcptidy_home)
        assert "mcptidy-keychain:" in config.read_text(encoding="utf-8")

        memory_keyring.set_password("mcptidy", account, DUMMY_STDIO)
        cleared = _post_json(port, "/api/secrets/delete-all", {"confirm": "delete-all"}, csrf)
        assert cleared["deleted"] is True
        assert DUMMY_STDIO not in json.dumps(cleared)
        assert memory_keyring.get_password("mcptidy", account) is None
    finally:
        _stop_setup(httpd)

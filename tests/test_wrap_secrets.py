from __future__ import annotations

import json
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring as FailKeyring

from mcptidy.cli import main
from mcptidy.keychain import KeychainUnavailable
from mcptidy.paths import profile_path
from mcptidy.runtime import servers_from_profile
from mcptidy.secrets import is_keychain_ref, resolve_server_secrets, secret_account
from mcptidy.wrap import unwrap_config, wrap_config

DUMMY_ENV = "dummy-stdio-api-key-VALUE-9f3a"
DUMMY_HEADER = "dummy-http-header-VALUE-7c1b"
DUMMY_LAUNCHER = "dummy-launcher-env-VALUE-2d8e"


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


def _stdio_server(python_cmd: str, count: int, prefix: str, env: dict | None = None) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    entry = {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}
    if env:
        entry["env"] = env
    return entry


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _assert_dummy_absent(text: str, *values: str) -> None:
    for value in values:
        assert value not in text


def _home_texts(home: Path) -> str:
    chunks = []
    for path in home.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


@pytest.mark.asyncio
async def test_wrap_moves_dummy_secrets_to_keychain(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "stdio": _stdio_server(
                python_cmd,
                20,
                "stdio",
                env={"FIRECRAWL_API_KEY": DUMMY_ENV, "LOG_LEVEL": "info"},
            ),
            "remote": {
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": f"Bearer {DUMMY_HEADER}", "X-Request-Id": "trace-1"},
            },
        },
    )
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="secrets",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20, "remote": 20},
    )
    wrapped_text = config.read_text(encoding="utf-8")
    profile_text = profile_path("secrets").read_text(encoding="utf-8")
    backup_text = Path(result["backup_path"]).read_text(encoding="utf-8")
    home_text = _home_texts(mcptidy_home)
    for blob in (wrapped_text, profile_text, backup_text, home_text):
        _assert_dummy_absent(blob, DUMMY_ENV, DUMMY_HEADER)
    profile = json.loads(profile_text)
    stdio_env = profile["wrapped_servers"]["stdio"]["env"]
    remote_headers = profile["wrapped_servers"]["remote"]["headers"]
    assert is_keychain_ref(stdio_env["FIRECRAWL_API_KEY"])
    assert stdio_env["LOG_LEVEL"] == "info"
    assert is_keychain_ref(remote_headers["Authorization"])
    assert remote_headers["X-Request-Id"] == "trace-1"
    original_env = profile["original"]["mcpServers"]["stdio"]["env"]
    assert is_keychain_ref(original_env["FIRECRAWL_API_KEY"])
    stored = {username: value for (_service, username), value in memory_keyring._data.items()}
    assert stored[secret_account("secrets", "stdio", "env", "FIRECRAWL_API_KEY")] == DUMMY_ENV
    assert stored[secret_account("secrets", "remote", "headers", "Authorization")] == f"Bearer {DUMMY_HEADER}"
    wrapped = json.loads(wrapped_text)
    assert "stdio" not in wrapped["mcpServers"]
    assert "remote" not in wrapped["mcpServers"]
    assert "mcptidy" in wrapped["mcpServers"]
    assert list(mcptidy_home.rglob("tokens.json")) == []
    servers = servers_from_profile("secrets")
    assert servers["stdio"].env is not None
    assert is_keychain_ref(servers["stdio"].env["FIRECRAWL_API_KEY"])
    resolved_stdio = resolve_server_secrets(servers["stdio"].raw)
    resolved_remote = resolve_server_secrets(servers["remote"].raw)
    assert resolved_stdio["env"]["FIRECRAWL_API_KEY"] == DUMMY_ENV
    assert resolved_remote["headers"]["Authorization"] == f"Bearer {DUMMY_HEADER}"
    assert servers["stdio"].auth is not None
    assert servers["stdio"].auth["kind"] == "api_key"
    assert servers["remote"].auth is not None


@pytest.mark.asyncio
async def test_wrap_missing_keychain_fails_closed(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    _install_keyring(monkeypatch, FailKeyring())
    config = tmp_path / "mcp.json"
    original = {
        "stdio": _stdio_server(python_cmd, 20, "stdio", env={"OPENAI_API_KEY": DUMMY_ENV}),
    }
    _write_config(config, original)
    before = config.read_text(encoding="utf-8")
    with pytest.raises(KeychainUnavailable, match="plaintext file"):
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="secrets",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={"stdio": 20},
        )
    assert config.read_text(encoding="utf-8") == before
    assert not profile_path("secrets").exists()
    leftovers = [path for path in mcptidy_home.rglob("*") if path.is_file()]
    assert leftovers == []
    assert list(tmp_path.rglob("tokens.json")) == []
    home_text = _home_texts(mcptidy_home)
    _assert_dummy_absent(home_text, DUMMY_ENV)
    _assert_dummy_absent(config.read_text(encoding="utf-8"), "mcptidy-keychain:")


@pytest.mark.asyncio
async def test_wrap_without_secrets_does_not_need_keychain(
    tmp_path, mcptidy_home, python_cmd, monkeypatch
):
    _install_keyring(monkeypatch, FailKeyring())
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 20, "noisy")})
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="plain",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    assert result["backup_path"]
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" in wrapped["mcpServers"]


@pytest.mark.asyncio
async def test_unwrap_writes_references_not_secrets(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "stdio": _stdio_server(
                python_cmd,
                20,
                "stdio",
                env={"FIRECRAWL_API_KEY": DUMMY_ENV, "LOG_LEVEL": "info"},
            ),
            "remote": {
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": f"Bearer {DUMMY_HEADER}"},
            },
        },
        "keep": True,
    }
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="secrets",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20, "remote": 20},
    )
    result = unwrap_config(config_path=str(config), client=None, profile="secrets")
    restored_text = config.read_text(encoding="utf-8")
    _assert_dummy_absent(restored_text, DUMMY_ENV, DUMMY_HEADER)
    restored = json.loads(restored_text)
    assert restored["keep"] is True
    assert "mcptidy" not in restored["mcpServers"]
    stdio = restored["mcpServers"]["stdio"]
    remote = restored["mcpServers"]["remote"]
    assert stdio["command"] == python_cmd
    assert stdio["args"] == original["mcpServers"]["stdio"]["args"]
    assert stdio["env"]["LOG_LEVEL"] == "info"
    assert is_keychain_ref(stdio["env"]["FIRECRAWL_API_KEY"])
    assert remote["url"] == "https://mcp.example.com/mcp"
    assert is_keychain_ref(remote["headers"]["Authorization"])
    assert result["secrets_as_references"] is True
    stored = {username: value for (_service, username), value in memory_keyring._data.items()}
    assert DUMMY_ENV in stored.values()
    assert f"Bearer {DUMMY_HEADER}" in stored.values()


@pytest.mark.asyncio
async def test_unwrap_old_plaintext_profile_fails_closed_without_keychain(
    tmp_path, mcptidy_home, python_cmd, monkeypatch, memory_keyring
):
    config = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "stdio": _stdio_server(python_cmd, 20, "stdio", env={"OPENAI_API_KEY": DUMMY_ENV}),
        }
    }
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="legacy",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20},
    )
    wrapped_text = config.read_text(encoding="utf-8")
    profile = json.loads(profile_path("legacy").read_text(encoding="utf-8"))
    profile["original"] = original
    profile["wrapped_servers"]["stdio"]["env"] = {"OPENAI_API_KEY": DUMMY_ENV}
    profile_path("legacy").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    _install_keyring(monkeypatch, FailKeyring())
    with pytest.raises(KeychainUnavailable, match="plaintext file"):
        unwrap_config(config_path=str(config), client=None, profile="legacy")
    assert config.read_text(encoding="utf-8") == wrapped_text
    _assert_dummy_absent(config.read_text(encoding="utf-8"), DUMMY_ENV)


def test_cli_wrap_missing_keychain_prints_clear_error(
    tmp_path, mcptidy_home, python_cmd, monkeypatch, capsys
):
    _install_keyring(monkeypatch, FailKeyring())
    config = tmp_path / "mcp.json"
    _write_config(config, {"stdio": _stdio_server(python_cmd, 4, "stdio", env={"API_KEY": DUMMY_ENV})})

    async def _counts(_config):
        return {"stdio": 4}

    monkeypatch.setattr("mcptidy.wrap.count_tools_for_wrap", _counts)
    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--profile", "cli"])
    captured = capsys.readouterr()
    assert code == 1
    assert "OS keychain is unavailable" in captured.err
    assert "plaintext file" in captured.err
    assert DUMMY_ENV not in captured.err
    assert DUMMY_ENV not in captured.out
    assert not profile_path("cli").exists()


@pytest.mark.asyncio
async def test_wrap_launcher_env_secret_is_not_written(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    inner = _stdio_server(python_cmd, 18, "inner")
    launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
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
                    "--",
                    inner["command"],
                    *inner["args"],
                ],
                "env": {"EXAMPLE_API_KEY": DUMMY_LAUNCHER},
            }
        },
    )
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="launcher",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"firecrawl": 18},
    )
    profile_text = profile_path("launcher").read_text(encoding="utf-8")
    backup_text = Path(result["backup_path"]).read_text(encoding="utf-8")
    wrapped_text = config.read_text(encoding="utf-8")
    for blob in (profile_text, backup_text, wrapped_text, _home_texts(mcptidy_home)):
        _assert_dummy_absent(blob, DUMMY_LAUNCHER)
    profile = json.loads(profile_text)
    assert is_keychain_ref(profile["wrapped_servers"]["firecrawl"]["env"]["EXAMPLE_API_KEY"])
    assert is_keychain_ref(profile["launcher_servers"]["firecrawl"]["env"]["EXAMPLE_API_KEY"])
    stored = {username: value for (_service, username), value in memory_keyring._data.items()}
    assert DUMMY_LAUNCHER in stored.values()
    servers = servers_from_profile("launcher")
    assert servers["firecrawl"].env is not None
    assert is_keychain_ref(servers["firecrawl"].env["EXAMPLE_API_KEY"])
    resolved = resolve_server_secrets(servers["firecrawl"].raw)
    assert resolved["env"]["EXAMPLE_API_KEY"] == DUMMY_LAUNCHER
    assert "fastmcp-apikey-oauth" not in servers["firecrawl"].args
    assert servers["firecrawl"].auth is not None
    assert servers["firecrawl"].auth["credentials"][0]["name"] == "EXAMPLE_API_KEY"

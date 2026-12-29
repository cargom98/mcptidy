from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from keyring.backends.fail import Keyring as FailKeyring

from mcptidy.cli import main
from mcptidy.config import parse_server
from mcptidy.keychain import KeychainUnavailable
from mcptidy.paths import profile_path
from mcptidy.redact import REDACTED, redact_upstream_error
from mcptidy.runtime import servers_from_profile
from mcptidy.secrets import (
    is_keychain_ref,
    iter_arg_secret_slots,
    redact_server_entry,
    resolve_server_secrets,
    secret_account,
    server_has_plaintext_secrets,
)
from mcptidy.setup import payload_has_secret_values
from mcptidy.urls import validate_mcp_http_url
from mcptidy.wrap import unwrap_config, wrap_config

DUMMY_API_KEY = "dummy-arg-api-key-VALUE-aa47"
DUMMY_TOKEN = "dummy-arg-token-VALUE-bb47"
DUMMY_HEADER = "dummy-arg-header-VALUE-cc47"
DUMMY_QUERY = "dummy-url-query-VALUE-dd47"
DUMMY_POS = "ghp_abcdefghijklmnopqrstuvwxyz12"
DUMMY_OPENAI = "sk-abcdefghijklmnopqrstuvwxyz"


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


def _stdio_server(python_cmd: str, extra_args: list[str] | None = None) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    args = [str(script), "--count", "20", "--prefix", "stdio"]
    if extra_args:
        args.extend(extra_args)
    return {"command": python_cmd, "args": args}


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _assert_absent(text: str, *values: str) -> None:
    for value in values:
        assert value not in text


def _home_texts(home: Path) -> str:
    chunks = []
    for path in home.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def _query_map(url: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


def test_arg_secret_detection_covers_reported_forms_and_skips_normal_args():
    detected = iter_arg_secret_slots(
        [
            "server.py",
            "--count",
            "20",
            "--prefix",
            "stdio",
            f"--api-key={DUMMY_API_KEY}",
            "--token",
            DUMMY_TOKEN,
            "--header",
            f"Authorization: Bearer {DUMMY_HEADER}",
            "--header",
            "Content-Type: application/json",
            "--key-file",
            "/tmp/id_rsa",
            "--private-key",
            r"C:\keys\id_rsa",
            DUMMY_POS,
            DUMMY_OPENAI,
        ]
    )
    stored = {secret for _index, secret, _template in detected}
    assert stored == {DUMMY_API_KEY, DUMMY_TOKEN, f"Authorization: Bearer {DUMMY_HEADER}", DUMMY_POS, DUMMY_OPENAI}


def test_normal_stdio_args_are_not_treated_as_secrets(python_cmd):
    raw = _stdio_server(python_cmd)
    assert server_has_plaintext_secrets(raw) is False
    redacted = redact_server_entry("stdio", raw, profile="plain", store=False)
    assert redacted["args"] == raw["args"]


def test_url_query_secret_names_are_detected_and_ordinary_params_are_not():
    secret_url = f"https://mcp.example.com/mcp?api_key={DUMMY_QUERY}&limit=10"
    plain_url = "https://mcp.example.com/mcp?limit=10&cursor=abc&monkey=1"
    assert server_has_plaintext_secrets({"url": secret_url}) is True
    assert server_has_plaintext_secrets({"url": plain_url}) is False
    redacted = redact_server_entry("remote", {"url": secret_url}, profile="q", store=False)
    query = _query_map(redacted["url"])
    assert is_keychain_ref(query["api_key"])
    assert query["limit"] == "10"
    assert DUMMY_QUERY not in redacted["url"]


def test_url_validation_errors_hide_query_values():
    url = f"http://example.com/mcp?api_key={DUMMY_QUERY}&token={DUMMY_TOKEN}"
    with pytest.raises(ValueError, match="HTTPS|loopback") as caught:
        validate_mcp_http_url(url, server_name="remote")
    message = str(caught.value)
    assert DUMMY_QUERY not in message
    assert DUMMY_TOKEN not in message
    assert "example.com" in message


def test_redact_covers_flag_and_query_forms():
    text = (
        f"bad --api-key={DUMMY_API_KEY} --token {DUMMY_TOKEN} "
        f"--header Authorization: Bearer {DUMMY_HEADER} "
        f"https://mcp.example.com/mcp?api_key={DUMMY_QUERY}"
    )
    redacted = redact_upstream_error(text)
    _assert_absent(redacted, DUMMY_API_KEY, DUMMY_TOKEN, DUMMY_HEADER, DUMMY_QUERY)
    assert REDACTED in redacted or "[redacted-url]" in redacted


@pytest.mark.asyncio
async def test_wrap_moves_arg_and_query_secrets_to_keychain(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    stdio = _stdio_server(
        python_cmd,
        [
            f"--api-key={DUMMY_API_KEY}",
            "--token",
            DUMMY_TOKEN,
            "--header",
            f"Authorization: Bearer {DUMMY_HEADER}",
            DUMMY_POS,
        ],
    )
    remote = {
        "url": f"https://mcp.example.com/mcp?api_key={DUMMY_QUERY}&limit=10",
        "headers": {"X-Request-Id": "trace-1"},
    }
    _write_config(config, {"stdio": stdio, "remote": remote})
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="args",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20, "remote": 20},
    )
    wrapped_text = config.read_text(encoding="utf-8")
    profile_text = profile_path("args").read_text(encoding="utf-8")
    backup_text = Path(result["backup_path"]).read_text(encoding="utf-8")
    home_text = _home_texts(mcptidy_home)
    secrets = (DUMMY_API_KEY, DUMMY_TOKEN, DUMMY_HEADER, DUMMY_QUERY, DUMMY_POS)
    for blob in (wrapped_text, profile_text, backup_text, home_text):
        _assert_absent(blob, *secrets)
    profile = json.loads(profile_text)
    args = profile["wrapped_servers"]["stdio"]["args"]
    assert args[1:5] == stdio["args"][1:5]
    assert args[5].startswith("--api-key=mcptidy-keychain:")
    assert is_keychain_ref(args[7])
    assert is_keychain_ref(args[9])
    assert is_keychain_ref(args[10])
    query = _query_map(profile["wrapped_servers"]["remote"]["url"])
    assert is_keychain_ref(query["api_key"])
    assert query["limit"] == "10"
    stored = {username: value for (_service, username), value in memory_keyring._data.items()}
    assert stored[secret_account("args", "stdio", "args", "5")] == DUMMY_API_KEY
    assert stored[secret_account("args", "stdio", "args", "7")] == DUMMY_TOKEN
    assert stored[secret_account("args", "stdio", "args", "9")] == f"Authorization: Bearer {DUMMY_HEADER}"
    assert stored[secret_account("args", "stdio", "args", "10")] == DUMMY_POS
    assert stored[secret_account("args", "remote", "url", "api_key")] == DUMMY_QUERY
    servers = servers_from_profile("args")
    resolved_stdio = resolve_server_secrets(servers["stdio"].raw)
    resolved_remote = resolve_server_secrets(servers["remote"].raw)
    assert resolved_stdio["args"][5] == f"--api-key={DUMMY_API_KEY}"
    assert resolved_stdio["args"][7] == DUMMY_TOKEN
    assert resolved_stdio["args"][9] == f"Authorization: Bearer {DUMMY_HEADER}"
    assert resolved_stdio["args"][10] == DUMMY_POS
    assert _query_map(resolved_remote["url"])["api_key"] == DUMMY_QUERY
    assert payload_has_secret_values(profile) is False
    assert list(mcptidy_home.rglob("tokens.json")) == []


@pytest.mark.asyncio
async def test_wrap_arg_secrets_fail_closed_without_keychain(
    tmp_path, mcptidy_home, python_cmd, monkeypatch
):
    _install_keyring(monkeypatch, FailKeyring())
    config = tmp_path / "mcp.json"
    _write_config(config, {"stdio": _stdio_server(python_cmd, [f"--api-key={DUMMY_API_KEY}"])})
    before = config.read_text(encoding="utf-8")
    with pytest.raises(KeychainUnavailable, match="plaintext file"):
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="args",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={"stdio": 20},
        )
    assert config.read_text(encoding="utf-8") == before
    assert not profile_path("args").exists()
    leftovers = [path for path in mcptidy_home.rglob("*") if path.is_file()]
    assert leftovers == []
    _assert_absent(_home_texts(mcptidy_home), DUMMY_API_KEY)


@pytest.mark.asyncio
async def test_unwrap_restores_arg_and_query_secrets(
    tmp_path, mcptidy_home, python_cmd, memory_keyring
):
    config = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "stdio": _stdio_server(python_cmd, [f"--api-key={DUMMY_API_KEY}", "--token", DUMMY_TOKEN]),
            "remote": {"url": f"https://mcp.example.com/mcp?access_token={DUMMY_QUERY}&limit=3"},
        }
    }
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="restore-args",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20, "remote": 20},
    )
    unwrap_config(config_path=str(config), client=None, profile="restore-args")
    referenced = config.read_text(encoding="utf-8")
    _assert_absent(referenced, DUMMY_API_KEY, DUMMY_TOKEN, DUMMY_QUERY)
    assert "mcptidy-keychain:" in referenced
    unwrap_config(
        config_path=str(config),
        client=None,
        profile="restore-args",
        restore_secrets=True,
    )
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert restored["mcpServers"]["stdio"]["args"][-3:] == [
        f"--api-key={DUMMY_API_KEY}",
        "--token",
        DUMMY_TOKEN,
    ]
    assert _query_map(restored["mcpServers"]["remote"]["url"])["access_token"] == DUMMY_QUERY
    _assert_absent(profile_path("restore-args").read_text(encoding="utf-8"), DUMMY_API_KEY, DUMMY_QUERY)


@pytest.mark.asyncio
async def test_command_list_api_key_is_vaulted(tmp_path, mcptidy_home, python_cmd, memory_keyring):
    config = tmp_path / "mcp.json"
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    _write_config(
        config,
        {
            "stdio": {
                "command": [
                    python_cmd,
                    str(script),
                    "--count",
                    "20",
                    "--prefix",
                    "stdio",
                    f"--api-key={DUMMY_API_KEY}",
                ],
            }
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="cmdlist",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"stdio": 20},
    )
    profile_text = profile_path("cmdlist").read_text(encoding="utf-8")
    _assert_absent(profile_text, DUMMY_API_KEY)
    profile = json.loads(profile_text)
    original_command = profile["original"]["mcpServers"]["stdio"]["command"]
    assert original_command[-1].startswith("--api-key=mcptidy-keychain:")
    wrapped_args = profile["wrapped_servers"]["stdio"]["args"]
    assert wrapped_args[-1].startswith("--api-key=mcptidy-keychain:")


def test_cli_url_error_hides_query_secret(tmp_path, capsys):
    config = tmp_path / "mcp.json"
    url = f"http://example.com/mcp?api_key={DUMMY_QUERY}"
    _write_config(config, {"remote": {"url": url}})
    code = main(["audit", "--config", str(config)])
    captured = capsys.readouterr()
    assert code == 1
    _assert_absent(captured.out, DUMMY_QUERY)
    _assert_absent(captured.err, DUMMY_QUERY)


def test_parse_server_keeps_query_for_connect():
    url = f"https://mcp.example.com/mcp?api_key={DUMMY_QUERY}&limit=10"
    spec = parse_server("remote", {"url": url})
    assert spec.url == url
    assert DUMMY_QUERY in (spec.url or "")


@pytest.mark.asyncio
async def test_stdio_child_stderr_redacts_arg_secrets(
    tmp_path, python_cmd, monkeypatch, capsys
):
    from mcptidy.upstream import fetch_server_tools

    monkeypatch.setenv("MCPTIDY_ECHO_ARGS", "1")
    spec = parse_server("stdio", _stdio_server(python_cmd, [f"--api-key={DUMMY_API_KEY}"]))
    await fetch_server_tools(spec, oauth=False)
    captured = capsys.readouterr()
    assert DUMMY_API_KEY not in captured.err
    assert DUMMY_API_KEY not in captured.out

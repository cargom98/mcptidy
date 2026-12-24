from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring as FailKeyring

from mcptidy.cli import main
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.secrets import make_keychain_ref, secret_account

DUMMY_OLD = "dummy-stored-api-key-VALUE-old-11"
DUMMY_NEW = "dummy-stored-api-key-VALUE-new-22"
DUMMY_OAUTH = "dummy-oauth-token-VALUE-33"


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


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _home_texts(home: Path) -> str:
    chunks = []
    for path in home.rglob("*"):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def _assert_absent(text: str, *values: str) -> None:
    for value in values:
        assert value not in text


def test_secrets_list_shows_refs_not_values(tmp_path, mcptidy_home, memory_keyring, capsys):
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {"keyed": {"command": "npx", "args": ["server"], "env": {"EXAMPLE_API_KEY": DUMMY_OLD}}},
    )
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    memory_keyring.set_password("mcptidy", account, DUMMY_OLD)
    memory_keyring.set_password("other-service", "apikey:foreign", "foreign-secret-VALUE")

    assert main(["secrets", "list", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    ref = make_keychain_ref(account)
    assert ref in captured.out
    _assert_absent(captured.out + captured.err, DUMMY_OLD, "foreign-secret-VALUE")
    _assert_absent(_home_texts(mcptidy_home), DUMMY_OLD)

    assert main(["secrets", "list", "--json", "--config", str(config)]) == 0
    payload = json.loads(capsys.readouterr().out)
    blob = json.dumps(payload)
    assert payload["count"] >= 1
    assert any(item["ref"] == ref for item in payload["secrets"])
    _assert_absent(blob, DUMMY_OLD, "foreign-secret-VALUE")
    assert all("value" not in item for item in payload["secrets"])


@pytest.mark.asyncio
async def test_secrets_delete_one_and_update_without_rewriting_config(
    tmp_path, mcptidy_home, memory_keyring, capsys, monkeypatch
):
    config = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "keyed": {
                "command": "npx",
                "args": ["server"],
                "env": {
                    "EXAMPLE_API_KEY": make_keychain_ref(
                        secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
                    )
                },
            }
        }
    }
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    before = config.read_text(encoding="utf-8")
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    ref = make_keychain_ref(account)
    memory_keyring.set_password("mcptidy", account, DUMMY_OLD)

    monkeypatch.setattr("sys.stdin", io.StringIO(DUMMY_NEW + "\n"))
    assert main(["secrets", "update", ref, "--stdin", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert "Updated" in captured.out
    _assert_absent(captured.out + captured.err, DUMMY_OLD, DUMMY_NEW)
    assert memory_keyring.get_password("mcptidy", account) == DUMMY_NEW
    assert config.read_text(encoding="utf-8") == before
    _assert_absent(_home_texts(mcptidy_home), DUMMY_OLD, DUMMY_NEW)

    assert main(["secrets", "delete", ref, "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert "Deleted" in captured.out
    _assert_absent(captured.out + captured.err, DUMMY_NEW)
    assert memory_keyring.get_password("mcptidy", account) is None
    assert config.read_text(encoding="utf-8") == before
    assert "mcptidy-keychain:" in config.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_secrets_delete_all_requires_confirmation_and_clears_oauth(
    tmp_path, memory_keyring, capsys
):
    config = tmp_path / "mcp.json"
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    _write_config(
        config,
        {
            "keyed": {
                "command": "npx",
                "args": ["server"],
                "env": {"EXAMPLE_API_KEY": make_keychain_ref(account)},
            }
        },
    )
    memory_keyring.set_password("mcptidy", account, DUMMY_OLD)
    store = KeyringOAuthStore()
    tokens = json.dumps(
        {"context": {"server_url": "https://mcp.example/mcp", "user_id": "local"}, "tokens": {"access": DUMMY_OAUTH}}
    )
    assert await store.compare_and_set("tokens/demo", None, tokens, None) is True
    store.remember_target("demo", "https://mcp.example/mcp")

    assert main(["secrets", "delete", "--all", "--config", str(config)]) == 2
    captured = capsys.readouterr()
    assert "without confirmation" in captured.err
    _assert_absent(captured.out + captured.err, DUMMY_OLD, DUMMY_OAUTH)
    assert memory_keyring.get_password("mcptidy", account) == DUMMY_OLD
    assert store.list_targets() == ["demo"]

    assert main(["secrets", "delete", "--all", "--yes", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert "Deleted" in captured.out
    _assert_absent(captured.out + captured.err, DUMMY_OLD, DUMMY_OAUTH)
    assert memory_keyring.get_password("mcptidy", account) is None
    assert store.list_targets() == []
    assert await store.get("tokens/demo") is None
    leftover_values = [value for (service, _user), value in memory_keyring._data.items() if service == "mcptidy"]
    assert leftover_values == []


def test_secrets_commands_fail_closed_without_keychain(monkeypatch, tmp_path, capsys):
    _install_keyring(monkeypatch, FailKeyring())
    assert main(["secrets", "list"]) == 1
    captured = capsys.readouterr()
    assert "OS keychain is unavailable" in captured.err
    assert "plaintext" in captured.err
    assert list(tmp_path.rglob("tokens.json")) == []


def test_secrets_update_rejects_oauth_and_empty_value(tmp_path, memory_keyring, capsys, monkeypatch):
    store = KeyringOAuthStore()
    store.remember_target("demo", "https://mcp.example/mcp")
    monkeypatch.setattr("sys.stdin", io.StringIO(DUMMY_NEW + "\n"))
    assert main(["secrets", "update", "demo", "--stdin"]) == 1
    captured = capsys.readouterr()
    assert "API-key" in captured.err
    _assert_absent(captured.out + captured.err, DUMMY_NEW)

    config = tmp_path / "mcp.json"
    account = secret_account("default", "keyed", "env", "EXAMPLE_API_KEY")
    _write_config(
        config,
        {"keyed": {"command": "npx", "args": ["server"], "env": {"EXAMPLE_API_KEY": DUMMY_OLD}}},
    )
    memory_keyring.set_password("mcptidy", account, DUMMY_OLD)
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert main(["secrets", "update", make_keychain_ref(account), "--stdin", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert "replacement secret" in captured.err.lower() or "replacement secret" in captured.out.lower()
    assert memory_keyring.get_password("mcptidy", account) == DUMMY_OLD

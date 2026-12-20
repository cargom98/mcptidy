from __future__ import annotations

from pathlib import Path

import pytest
from keyring.backends.fail import Keyring as FailKeyring

from mcptidy.keychain import KeychainUnavailable, assert_secure_keyring, get_secret, set_secret
from mcptidy.oauth_store import KeyringOAuthStore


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


@pytest.fixture
def memory_keyring(monkeypatch):
    backend = MemoryKeyring()
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    monkeypatch.setattr("keyring.get_password", backend.get_password)
    monkeypatch.setattr("keyring.set_password", backend.set_password)
    monkeypatch.setattr("keyring.delete_password", backend.delete_password)
    return backend


def test_secure_backend_roundtrip(memory_keyring):
    assert_secure_keyring()
    set_secret("oauth:demo", "secret-token")
    assert get_secret("oauth:demo") == "secret-token"


def test_fail_closed_when_backend_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr("keyring.get_keyring", lambda: FailKeyring())
    with pytest.raises(KeychainUnavailable):
        assert_secure_keyring()
    with pytest.raises(KeychainUnavailable):
        set_secret("oauth:demo", "nope")
    leftovers = list(tmp_path.rglob("tokens.json")) + list(Path.home().rglob("tokens.json"))
    assert leftovers == []


@pytest.mark.asyncio
async def test_oauth_store_uses_keyring_not_plaintext(memory_keyring, mcptidy_home, tmp_path):
    store = KeyringOAuthStore()
    stored = await store.compare_and_set("tokens/abc", None, '{"access":"tok"}', None)
    assert stored is True
    assert await store.get("tokens/abc") == '{"access":"tok"}'
    store.remember_target("notion", "https://mcp.example/mcp")
    assert "notion" in store.list_targets()
    assert list(mcptidy_home.rglob("tokens.json")) == []
    assert list(tmp_path.rglob("tokens.json")) == []
    # Secrets live only in the mocked keyring map.
    assert any("tok" in value for value in memory_keyring._data.values())


@pytest.mark.asyncio
async def test_oauth_store_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("keyring.get_keyring", lambda: FailKeyring())
    store = KeyringOAuthStore()
    with pytest.raises(KeychainUnavailable):
        await store.compare_and_set("tokens/abc", None, "secret", None)
    assert list(tmp_path.rglob("*.json")) == []

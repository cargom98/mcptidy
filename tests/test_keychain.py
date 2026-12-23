from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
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


class SlowMemoryKeyring(MemoryKeyring):
    """Widen the compare-and-set race window for concurrency tests."""

    def get_password(self, service: str, username: str) -> str | None:
        time.sleep(0.01)
        return super().get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        time.sleep(0.01)
        super().set_password(service, username, password)


class FileBackedKeyring:
    """Process-shareable test double. Production code never writes tokens here."""

    priority = 1.0

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, str]) -> None:
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def get_password(self, service: str, username: str) -> str | None:
        time.sleep(0.01)
        return self._load().get(f"{service}\0{username}")

    def set_password(self, service: str, username: str, password: str) -> None:
        time.sleep(0.01)
        data = self._load()
        data[f"{service}\0{username}"] = password
        self._save(data)

    def delete_password(self, service: str, username: str) -> None:
        data = self._load()
        data.pop(f"{service}\0{username}", None)
        self._save(data)


def _install_keyring(monkeypatch, backend) -> None:
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    monkeypatch.setattr("keyring.get_password", backend.get_password)
    monkeypatch.setattr("keyring.set_password", backend.set_password)
    monkeypatch.setattr("keyring.delete_password", backend.delete_password)


def _cas_increment_worker(home: str, backend_path: str, steps: int) -> int:
    """Increment a shared counter with compare-and-set retries. Used by process tests."""

    os.environ["MCPTIDY_HOME"] = home
    import keyring

    backend = FileBackedKeyring(Path(backend_path))
    keyring.get_keyring = lambda: backend  # type: ignore[method-assign]
    keyring.get_password = backend.get_password  # type: ignore[method-assign]
    keyring.set_password = backend.set_password  # type: ignore[method-assign]
    keyring.delete_password = backend.delete_password  # type: ignore[method-assign]

    store = KeyringOAuthStore()
    completed = 0
    for _ in range(steps):
        while True:
            current = asyncio.run(store.get("counter"))
            expected = current
            nxt = str(int(current or "0") + 1)
            if asyncio.run(store.compare_and_set("counter", expected, nxt, None)):
                completed += 1
                break
    return completed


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
async def test_logout_clears_only_the_matched_target(memory_keyring, mcptidy_home, capsys):
    from mcptidy.cli import main

    store = KeyringOAuthStore()
    notion_tokens = json.dumps(
        {"context": {"server_url": "https://mcp.notion.example/mcp", "user_id": "local"}, "tokens": {"access": "n"}}
    )
    github_tokens = json.dumps(
        {"context": {"server_url": "https://mcp.github.example/mcp", "user_id": "local"}, "tokens": {"access": "g"}}
    )
    assert await store.compare_and_set("tokens/notion", None, notion_tokens, None) is True
    assert await store.compare_and_set("tokens/github", None, github_tokens, None) is True
    store.remember_target("notion", "https://mcp.notion.example/mcp")
    store.remember_target("github", "https://mcp.github.example/mcp")

    assert main(["auth", "logout", "notion"]) == 0
    captured = capsys.readouterr()
    assert "Logged out notion." in captured.out
    assert "github" not in captured.out
    assert store.list_targets() == ["github"]
    assert await store.get("tokens/notion") is None
    assert await store.get("tokens/github") == github_tokens
    assert store.target_url("github") == "https://mcp.github.example/mcp"
    leftovers = list(mcptidy_home.rglob("tokens.json"))
    assert leftovers == []


@pytest.mark.asyncio
async def test_oauth_store_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("keyring.get_keyring", lambda: FailKeyring())
    store = KeyringOAuthStore()
    with pytest.raises(KeychainUnavailable):
        await store.compare_and_set("tokens/abc", None, "secret", None)
    assert list(tmp_path.rglob("*.json")) == []


def test_insecure_keyring_env_does_not_disable_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("MCPTIDY_ALLOW_INSECURE_KEYRING", "1")
    monkeypatch.setattr("keyring.get_keyring", lambda: FailKeyring())
    with pytest.raises(KeychainUnavailable):
        assert_secure_keyring()
    with pytest.raises(KeychainUnavailable):
        set_secret("oauth:demo", "nope")
    leftovers = list(tmp_path.rglob("tokens.json")) + list(Path.home().rglob("tokens.json"))
    assert leftovers == []


def test_concurrent_thread_cas_does_not_lose_writes(monkeypatch, mcptidy_home):
    backend = SlowMemoryKeyring()
    _install_keyring(monkeypatch, backend)
    store = KeyringOAuthStore()
    assert asyncio.run(store.compare_and_set("counter", None, "0", None)) is True

    workers = 8
    steps = 10

    def _thread_increment() -> int:
        local = KeyringOAuthStore()
        completed = 0
        for _ in range(steps):
            while True:
                current = asyncio.run(local.get("counter"))
                nxt = str(int(current or "0") + 1)
                if asyncio.run(local.compare_and_set("counter", current, nxt, None)):
                    completed += 1
                    break
        return completed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        done = sum(pool.map(lambda _: _thread_increment(), range(workers)))
    assert done == workers * steps
    assert asyncio.run(store.get("counter")) == str(workers * steps)

    lock_path = mcptidy_home / "oauth-store.lock"
    assert lock_path.is_file()
    payload = lock_path.read_bytes()
    assert payload in (b"", b"\0")
    assert b"tok" not in payload
    assert b"counter" not in payload
    assert b"secret" not in payload


def test_concurrent_process_cas_does_not_lose_writes(mcptidy_home, tmp_path):
    backend_path = tmp_path / "test-keyring.json"
    backend = FileBackedKeyring(backend_path)
    backend.set_password("mcptidy", "oauth:counter", json.dumps({"value": "0", "expires_at": None}))

    workers = 4
    steps = 8
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as pool:
        futures = [
            pool.submit(_cas_increment_worker, str(mcptidy_home), str(backend_path), steps)
            for _ in range(workers)
        ]
        done = sum(future.result() for future in futures)
    assert done == workers * steps

    stored = json.loads(backend_path.read_text(encoding="utf-8"))
    envelope = json.loads(stored["mcptidy\0oauth:counter"])
    assert envelope["value"] == str(workers * steps)

    lock_path = mcptidy_home / "oauth-store.lock"
    assert lock_path.is_file()
    payload = lock_path.read_bytes()
    assert payload in (b"", b"\0")
    leftovers = list(mcptidy_home.rglob("tokens.json"))
    assert leftovers == []

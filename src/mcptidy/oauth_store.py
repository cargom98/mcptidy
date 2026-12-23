"""OAuth token store backed exclusively by the OS keychain."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcptidy.keychain import delete_secret, get_secret, set_secret
from mcptidy.log import get_logger
from mcptidy.paths import ensure_private_dir, mcptidy_home

log = get_logger("mcptidy.oauth")

INDEX_USER = "oauth-index"
TARGET_PREFIX = "oauth-target:"
_LOCK_NAME = "oauth-store.lock"
_LOCK_RETRY_S = 0.05
_LOCK_TIMEOUT_S = 30.0
_THREAD_LOCK = threading.RLock()


def _username_for_key(key: Any) -> str:
    return f"oauth:{key}"


def _unwrap_secret_value(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(envelope, dict) and isinstance(envelope.get("value"), str):
        return envelope["value"]
    return raw


def _server_url_from_secret(raw: str | None) -> str | None:
    text = _unwrap_secret_value(raw)
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    context = payload.get("context")
    if isinstance(context, dict):
        url = context.get("server_url")
        if isinstance(url, str) and url:
            return url
    return None


def oauth_store_lock_path() -> Path:
    return mcptidy_home() / _LOCK_NAME


def _open_lock_file(path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return fd


def _ensure_windows_lock_byte(fd: int) -> None:
    """Create the one-byte lock region after this process already holds the lock."""

    if os.fstat(fd).st_size >= 1:
        return
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, b"\0")
    os.lseek(fd, 0, os.SEEK_SET)


def _acquire_os_lock(fd: int) -> None:
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    if sys.platform == "win32":
        import msvcrt

        # Windows byte-range locks are mandatory. Lock first, then write the
        # dummy byte; writing byte 0 while another process holds the lock
        # raises PermissionError instead of waiting.
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for the OAuth store lock") from None
                time.sleep(_LOCK_RETRY_S)
        _ensure_windows_lock_byte(fd)
        return
    import fcntl

    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for the OAuth store lock") from None
            time.sleep(_LOCK_RETRY_S)


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def oauth_store_lock() -> Iterator[None]:
    """Serialize OAuth keychain updates across threads and processes."""

    with _THREAD_LOCK:
        ensure_private_dir(mcptidy_home())
        fd = _open_lock_file(oauth_store_lock_path())
        try:
            _acquire_os_lock(fd)
            try:
                yield
            finally:
                _release_os_lock(fd)
        finally:
            os.close(fd)


class KeyringOAuthStore:
    """`mcp.client.oauth.OAuthStore` implementation that persists only in the OS keychain."""

    def __init__(self) -> None:
        self._memory_expiry: dict[str, float] = {}

    def _get_unlocked(self, key: Any) -> str | None:
        username = _username_for_key(key)
        raw = get_secret(username)
        if raw is None:
            return None
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if not isinstance(envelope, dict) or "value" not in envelope:
            return raw
        expires_at = envelope.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at <= time.time():
            delete_secret(username)
            return None
        value = envelope.get("value")
        return value if isinstance(value, str) else None

    async def get(self, key: Any, /) -> str | None:
        with oauth_store_lock():
            return self._get_unlocked(key)

    async def compare_and_set(
        self,
        key: Any,
        expected: str | None,
        value: str | None,
        ttl: int | None,
        /,
    ) -> bool:
        with oauth_store_lock():
            current = self._get_unlocked(key)
            if current != expected:
                return False
            username = _username_for_key(key)
            if value is None:
                delete_secret(username)
                self._forget_index(str(key))
                return True
            expires_at = (time.time() + ttl) if ttl else None
            envelope = json.dumps({"value": value, "expires_at": expires_at}, separators=(",", ":"))
            set_secret(username, envelope)
            self._remember_index(str(key))
            return True

    def remember_target(self, target: str, server_url: str) -> None:
        with oauth_store_lock():
            set_secret(f"{TARGET_PREFIX}{target}", server_url)
            targets = self._list_targets_unlocked()
            if target not in targets:
                targets.append(target)
                set_secret(INDEX_USER, json.dumps(targets))

    def list_targets(self) -> list[str]:
        with oauth_store_lock():
            return self._list_targets_unlocked()

    def _list_targets_unlocked(self) -> list[str]:
        raw = get_secret(INDEX_USER)
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if isinstance(data, list):
            return [str(item) for item in data]
        return []

    def target_url(self, target: str) -> str | None:
        with oauth_store_lock():
            return get_secret(f"{TARGET_PREFIX}{target}")

    def forget_target(self, target: str) -> None:
        with oauth_store_lock():
            delete_secret(f"{TARGET_PREFIX}{target}")
            targets = [item for item in self._list_targets_unlocked() if item != target]
            if targets:
                set_secret(INDEX_USER, json.dumps(targets))
            else:
                delete_secret(INDEX_USER)

    def _remember_index(self, key: str) -> None:
        raw = get_secret("oauth-keys")
        keys: list[str] = []
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, list):
                    keys = [str(item) for item in loaded]
            except json.JSONDecodeError:
                keys = []
        if key not in keys:
            keys.append(key)
            set_secret("oauth-keys", json.dumps(keys))

    def _forget_index(self, key: str) -> None:
        raw = get_secret("oauth-keys")
        if not raw:
            return
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(loaded, list):
            return
        keys = [str(item) for item in loaded if str(item) != key]
        if keys:
            set_secret("oauth-keys", json.dumps(keys))
        else:
            delete_secret("oauth-keys")

    def has_tokens_for_url(self, server_url: str) -> bool:
        """Return True when a stored OAuth secret or remembered target matches ``server_url``.

        Token values are never returned.
        """

        if not server_url:
            return False
        with oauth_store_lock():
            raw = get_secret("oauth-keys")
            keys: list[str] = []
            if raw:
                try:
                    loaded = json.loads(raw)
                except json.JSONDecodeError:
                    loaded = []
                if isinstance(loaded, list):
                    keys = [str(item) for item in loaded]
            for key in keys:
                stored_url = _server_url_from_secret(get_secret(_username_for_key(key)))
                if stored_url == server_url:
                    return True
            for target in self._list_targets_unlocked():
                if get_secret(f"{TARGET_PREFIX}{target}") == server_url:
                    return True
            return False

    def forget_oauth_for_urls(self, server_urls: set[str]) -> list[str]:
        """Delete OAuth secrets whose stored context matches one of ``server_urls``."""

        wanted = {url for url in server_urls if url}
        if not wanted:
            return []
        with oauth_store_lock():
            raw = get_secret("oauth-keys")
            keys: list[str] = []
            if raw:
                try:
                    loaded = json.loads(raw)
                except json.JSONDecodeError:
                    loaded = []
                if isinstance(loaded, list):
                    keys = [str(item) for item in loaded]
            kept: list[str] = []
            cleared: list[str] = []
            for key in keys:
                username = _username_for_key(key)
                stored_url = _server_url_from_secret(get_secret(username))
                if stored_url in wanted:
                    delete_secret(username)
                    cleared.append(key)
                else:
                    kept.append(key)
            if kept:
                set_secret("oauth-keys", json.dumps(kept))
            else:
                delete_secret("oauth-keys")
            return cleared

    def clear_all_oauth(self) -> list[str]:
        with oauth_store_lock():
            raw = get_secret("oauth-keys")
            cleared: list[str] = []
            if raw:
                try:
                    loaded = json.loads(raw)
                except json.JSONDecodeError:
                    loaded = []
                if isinstance(loaded, list):
                    for key in loaded:
                        delete_secret(_username_for_key(key))
                        cleared.append(str(key))
            delete_secret("oauth-keys")
            for target in self._list_targets_unlocked():
                delete_secret(f"{TARGET_PREFIX}{target}")
            delete_secret(INDEX_USER)
            return cleared

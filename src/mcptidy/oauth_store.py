"""OAuth token store backed exclusively by the OS keychain."""

from __future__ import annotations

import json
import time
from typing import Any

from mcptidy.keychain import delete_secret, get_secret, set_secret
from mcptidy.log import get_logger

log = get_logger("mcptidy.oauth")

INDEX_USER = "oauth-index"
TARGET_PREFIX = "oauth-target:"


def _username_for_key(key: Any) -> str:
    return f"oauth:{key}"


class KeyringOAuthStore:
    """`mcp.client.oauth.OAuthStore` implementation that persists only in the OS keychain."""

    def __init__(self) -> None:
        self._memory_expiry: dict[str, float] = {}

    async def get(self, key: Any, /) -> str | None:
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

    async def compare_and_set(
        self,
        key: Any,
        expected: str | None,
        value: str | None,
        ttl: int | None,
        /,
    ) -> bool:
        current = await self.get(key)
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
        set_secret(f"{TARGET_PREFIX}{target}", server_url)
        targets = self.list_targets()
        if target not in targets:
            targets.append(target)
            set_secret(INDEX_USER, json.dumps(targets))

    def list_targets(self) -> list[str]:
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
        return get_secret(f"{TARGET_PREFIX}{target}")

    def forget_target(self, target: str) -> None:
        delete_secret(f"{TARGET_PREFIX}{target}")
        targets = [item for item in self.list_targets() if item != target]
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

    def clear_all_oauth(self) -> list[str]:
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
        for target in self.list_targets():
            delete_secret(f"{TARGET_PREFIX}{target}")
        delete_secret(INDEX_USER)
        return cleared

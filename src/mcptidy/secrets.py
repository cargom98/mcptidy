"""Move secret-like env and header values into the OS keychain.

Profiles, backups, and restored configs store keychain references. Secret
values stay in the keychain. A missing keychain fails closed and never
falls back to a plaintext file.
"""

from __future__ import annotations

import json
import re
from typing import Any

from mcptidy.config import ensure_mapping, locate_server_maps
from mcptidy.keychain import KEYRING_SERVICE, KeychainUnavailable, assert_secure_keyring, get_secret, set_secret

REF_PREFIX = "mcptidy-keychain:"
_ACCOUNT_PREFIX = "apikey:"
_SECRET_FIELDS = ("env", "headers", "envHttpHeaders")

_SECRET_HEADER_NAMES = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-access-token",
    "x-auth",
}
_SECRET_NAME_RE = re.compile(
    r"(?i)(?:^|[_-])(?:"
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|secret|password|passwd|token|credential|"
    r"authorization|private[_-]?key|bearer|key"
    r")(?:$|[_-])"
)
_BEARER_VALUE_RE = re.compile(r"(?i)^(bearer|basic)\s+\S+")
_JWT_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_GITHUB_PAT_RE = re.compile(r"^(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}$")
_OPENAI_KEY_RE = re.compile(r"^sk-[A-Za-z0-9_-]{16,}$")
_SAFE_ACCOUNT_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SecretRefError(Exception):
    """A keychain reference could not be resolved."""


def is_keychain_ref(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(REF_PREFIX)


def make_keychain_ref(account: str, *, service: str = KEYRING_SERVICE) -> str:
    return f"{REF_PREFIX}{service}:{account}"


def parse_keychain_ref(value: str) -> tuple[str, str]:
    if not is_keychain_ref(value):
        raise SecretRefError(f"Not a keychain reference: {value!r}")
    rest = value[len(REF_PREFIX) :]
    service, sep, account = rest.partition(":")
    if not sep or not service or not account:
        raise SecretRefError(f"Malformed keychain reference: {value!r}")
    return service, account


def _safe_account_part(value: str) -> str:
    cleaned = _SAFE_ACCOUNT_RE.sub("_", str(value)).strip("._-")
    return cleaned or "unnamed"


def secret_account(profile: str, server: str, field: str, name: str) -> str:
    return (
        f"{_ACCOUNT_PREFIX}{_safe_account_part(profile)}:"
        f"{_safe_account_part(server)}:{_safe_account_part(field)}:{_safe_account_part(name)}"
    )


def looks_like_secret_value(value: str) -> bool:
    text = value.strip()
    if not text:
        return False
    if _BEARER_VALUE_RE.match(text):
        return True
    if _JWT_RE.match(text) or _GITHUB_PAT_RE.match(text) or _OPENAI_KEY_RE.match(text):
        return True
    return False


def is_secret_field(field: str, name: str, value: Any) -> bool:
    if is_keychain_ref(value):
        return False
    if value is None:
        return False
    text = str(value)
    if text == "":
        return False
    header_name = str(name).strip().lower()
    if field in {"headers", "envHttpHeaders"} and header_name in _SECRET_HEADER_NAMES:
        return True
    if _SECRET_NAME_RE.search(str(name)):
        return True
    return looks_like_secret_value(text)


def _iter_secret_maps(raw: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    for field in _SECRET_FIELDS:
        mapping = raw.get(field)
        if isinstance(mapping, dict):
            found.append((field, mapping))
    return found


def server_has_plaintext_secrets(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    for field, mapping in _iter_secret_maps(raw):
        for name, value in mapping.items():
            if is_secret_field(field, str(name), value):
                return True
    return False


def config_has_plaintext_secrets(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    for _path, servers in locate_server_maps(data):
        for raw in servers.values():
            if server_has_plaintext_secrets(raw):
                return True
    return False


def mapping_has_plaintext_secrets(servers: Any) -> bool:
    if not isinstance(servers, dict):
        return False
    return any(server_has_plaintext_secrets(raw) for raw in servers.values())


def payload_has_plaintext_secrets(payload: dict[str, Any]) -> bool:
    if config_has_plaintext_secrets(payload.get("original")):
        return True
    if mapping_has_plaintext_secrets(payload.get("wrapped_servers")):
        return True
    if mapping_has_plaintext_secrets(payload.get("launcher_servers")):
        return True
    return False


def payload_has_keychain_refs(payload: Any) -> bool:
    return _contains_keychain_ref(payload)


def _contains_keychain_ref(value: Any) -> bool:
    if is_keychain_ref(value):
        return True
    if isinstance(value, dict):
        return any(_contains_keychain_ref(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_keychain_ref(item) for item in value)
    return False


def _store_secret(account: str, value: str) -> None:
    set_secret(account, value)
    stored = get_secret(account)
    if stored != value:
        raise KeychainUnavailable(
            "OS keychain did not persist the secret. "
            "mcptidy will not store secrets in a plaintext file."
        )


def redact_server_entry(
    server: str,
    raw: dict[str, Any],
    *,
    profile: str,
    store: bool,
) -> dict[str, Any]:
    redacted = json.loads(json.dumps(raw))
    for field, mapping in _iter_secret_maps(redacted):
        updated = dict(mapping)
        for name, value in mapping.items():
            if is_keychain_ref(value):
                continue
            if not is_secret_field(field, str(name), value):
                continue
            account = secret_account(profile, server, field, str(name))
            if store:
                _store_secret(account, str(value))
            updated[name] = make_keychain_ref(account)
        redacted[field] = updated
    return redacted


def redact_server_mapping(
    servers: dict[str, Any],
    *,
    profile: str,
    store: bool,
) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for name, raw in servers.items():
        if isinstance(raw, dict):
            redacted[name] = redact_server_entry(str(name), raw, profile=profile, store=store)
        else:
            redacted[name] = raw
    return redacted


def redact_config_secrets(data: dict[str, Any], *, profile: str, store: bool) -> dict[str, Any]:
    redacted = json.loads(json.dumps(data))
    for path, servers in locate_server_maps(redacted):
        mapping = ensure_mapping(redacted, path)
        for name, raw in list(servers.items()):
            if isinstance(raw, dict):
                mapping[name] = redact_server_entry(str(name), raw, profile=profile, store=store)
    return redacted


def blob_has_plaintext_secrets(blob: Any) -> bool:
    if not isinstance(blob, dict):
        return False
    if payload_has_plaintext_secrets(blob):
        return True
    if config_has_plaintext_secrets(blob):
        return True
    return mapping_has_plaintext_secrets(blob)


def require_keychain_for_secrets(*blobs: Any) -> None:
    """Fail closed when any blob still holds plaintext secrets."""

    if any(blob_has_plaintext_secrets(blob) for blob in blobs):
        assert_secure_keyring()


def resolve_secret_value(value: Any) -> Any:
    if not is_keychain_ref(value):
        return value
    service, account = parse_keychain_ref(str(value))
    if service != KEYRING_SERVICE:
        raise SecretRefError(
            f"Keychain reference {value!r} uses service {service!r}; "
            f"mcptidy only reads service {KEYRING_SERVICE!r}."
        )
    try:
        stored = get_secret(account)
    except KeychainUnavailable:
        raise
    if stored is None:
        raise SecretRefError(
            f"OS keychain has no secret for {account!r}. "
            "mcptidy will not fall back to a plaintext secret file."
        )
    return stored


def resolve_server_secrets(raw: dict[str, Any]) -> dict[str, Any]:
    resolved = json.loads(json.dumps(raw))
    for field, mapping in _iter_secret_maps(resolved):
        resolved[field] = {name: resolve_secret_value(value) for name, value in mapping.items()}
    return resolved


def resolve_config_secrets(data: dict[str, Any]) -> dict[str, Any]:
    resolved = json.loads(json.dumps(data))
    for path, servers in locate_server_maps(resolved):
        mapping = ensure_mapping(resolved, path)
        for name, raw in list(servers.items()):
            if isinstance(raw, dict):
                mapping[name] = resolve_server_secrets(raw)
    return resolved

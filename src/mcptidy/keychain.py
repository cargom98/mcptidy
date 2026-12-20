"""OS keychain adapter. Tokens never go to a plaintext file; missing backends fail closed."""

from __future__ import annotations

import os
from typing import Any

import keyring
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError

KEYRING_SERVICE = "mcptidy"

_UNAVAILABLE = (
    "OS keychain is unavailable ({detail}). "
    "Install and unlock a keyring backend for this user "
    "(macOS Keychain, Windows Credential Manager, or a Linux Secret Service "
    "such as GNOME Keyring or KWallet). "
    "mcptidy will not store OAuth tokens in a plaintext file."
)

_INSECURE_MARKERS = (
    "fail.Keyring",
    "null.Keyring",
    "plaintext",
    "PlaintextKeyring",
    "keyrings.alt.file",
    "EncryptedKeyring",
    "keyring.backends.fail",
    "keyring.backends.null",
)


class KeychainUnavailable(Exception):
    """The process cannot read or write a secure OS keychain."""


def _backend_label(backend: Any) -> str:
    cls = type(backend)
    return f"{cls.__module__}.{cls.__name__}"


def _is_insecure_backend(backend: Any) -> bool:
    label = _backend_label(backend)
    lowered = label.lower()
    if any(marker.lower() in lowered for marker in _INSECURE_MARKERS):
        return True
    priority = getattr(backend, "priority", 1)
    try:
        if float(priority) <= 0:
            return True
    except (TypeError, ValueError):
        pass
    # Chainer is secure only when at least one nested backend is usable and secure.
    backends = getattr(backend, "backends", None)
    if backends:
        return all(_is_insecure_backend(child) for child in backends)
    return False


def assert_secure_keyring() -> Any:
    """Return the active keyring backend, or raise KeychainUnavailable."""

    if os.environ.get("MCPTIDY_ALLOW_INSECURE_KEYRING") == "1":
        # Test-only escape hatch used with an injected mock backend.
        return keyring.get_keyring()
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # pragma: no cover - defensive
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    if backend is None or _is_insecure_backend(backend):
        detail = _backend_label(backend) if backend is not None else "no backend"
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=detail))
    return backend


def get_secret(username: str) -> str | None:
    assert_secure_keyring()
    try:
        value = keyring.get_password(KEYRING_SERVICE, username)
    except NoKeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    except KeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    if value is None or value == "":
        return None
    return value


def set_secret(username: str, value: str) -> None:
    assert_secure_keyring()
    try:
        keyring.set_password(KEYRING_SERVICE, username, value)
    except NoKeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    except KeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc


def delete_secret(username: str) -> bool:
    assert_secure_keyring()
    try:
        existing = keyring.get_password(KEYRING_SERVICE, username)
        if existing is None:
            return False
        keyring.delete_password(KEYRING_SERVICE, username)
    except PasswordDeleteError:
        return False
    except NoKeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    except KeyringError as exc:
        raise KeychainUnavailable(_UNAVAILABLE.format(detail=exc)) from exc
    return True

"""OS keychain adapter. Tokens never go to a plaintext file; missing backends fail closed."""

from __future__ import annotations

from typing import Any

import keyring
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError

KEYRING_SERVICE = "mcptidy"

_UNAVAILABLE = (
    "OS keychain is unavailable ({detail}). "
    "Install and unlock a keyring backend for this user "
    "(macOS Keychain, Windows Credential Manager, or a Linux Secret Service "
    "such as GNOME Keyring or KWallet). "
    "mcptidy will not store secrets in a plaintext file."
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
    """Return the active keyring backend, or raise KeychainUnavailable.

    Fail-closed checks always run. Environment variables cannot select a
    plaintext, null, or otherwise insecure backend.
    """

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


def secret_exists(username: str) -> bool:
    """Return True when the OS keychain currently holds ``username``. Never returns the value."""

    return get_secret(username) is not None


def list_usernames() -> list[str] | None:
    """Return account names stored under service ``mcptidy``, or None if listing is unavailable.

    Secret values are never returned. Enumeration is limited to the mcptidy
    keychain service and does not read other services.
    """

    backend = assert_secure_keyring()
    try:
        return _enumerate_backend_usernames(backend)
    except KeychainUnavailable:
        raise
    except Exception:
        return None


def _enumerate_backend_usernames(backend: Any) -> list[str] | None:
    nested = getattr(backend, "backends", None)
    if nested:
        found: list[str] = []
        enumerated = False
        for child in nested:
            if child is None or _is_insecure_backend(child):
                continue
            listed = _enumerate_backend_usernames(child)
            if listed is None:
                continue
            enumerated = True
            found.extend(listed)
        if not enumerated:
            return None
        return sorted(set(found))

    label = _backend_label(backend).lower()
    if "windows" in label or "winvault" in label:
        return _enumerate_windows_usernames()
    if "macos" in label:
        return _enumerate_macos_usernames()
    if "secretservice" in label:
        return _enumerate_secret_service_usernames(backend)
    if "libsecret" in label:
        return _enumerate_libsecret_usernames(backend)
    return None


def _enumerate_windows_usernames() -> list[str] | None:
    import sys

    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    cred_enumerate = advapi32.CredEnumerateW
    cred_enumerate.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(CREDENTIALW))),
    ]
    cred_enumerate.restype = wintypes.BOOL
    cred_free = advapi32.CredFree
    cred_free.argtypes = [ctypes.c_void_p]
    cred_free.restype = None

    count = wintypes.DWORD(0)
    creds = ctypes.POINTER(ctypes.POINTER(CREDENTIALW))()
    if not cred_enumerate(None, 0, ctypes.byref(count), ctypes.byref(creds)):
        error = ctypes.get_last_error()
        if error == 1168:  # ERROR_NOT_FOUND
            return []
        return None
    found: list[str] = []
    suffix = f"@{KEYRING_SERVICE}"
    try:
        for index in range(count.value):
            cred = creds[index].contents
            target = cred.TargetName or ""
            username = cred.UserName or ""
            if target == KEYRING_SERVICE and username:
                found.append(username)
            elif target.endswith(suffix):
                account = target[: -len(suffix)]
                if account:
                    found.append(account)
    finally:
        cred_free(creds)
    return sorted(set(found))


def _enumerate_macos_usernames() -> list[str] | None:
    import sys

    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        from ctypes import byref, c_int32, c_void_p
        from ctypes.util import find_library
    except ImportError:
        return None

    security_path = find_library("Security")
    foundation_path = find_library("Foundation")
    core_path = find_library("CoreFoundation") or foundation_path
    if not security_path or not foundation_path or not core_path:
        return None
    security = ctypes.CDLL(security_path)
    foundation = ctypes.CDLL(foundation_path)
    core = ctypes.CDLL(core_path)

    cf_string_create = foundation.CFStringCreateWithCString
    cf_string_create.restype = c_void_p
    cf_string_create.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf_dict_create = foundation.CFDictionaryCreate
    cf_dict_create.restype = c_void_p
    cf_dict_create.argtypes = [
        c_void_p,
        c_void_p,
        c_void_p,
        c_int32,
        c_void_p,
        c_void_p,
    ]
    cf_dict_get = core.CFDictionaryGetValue
    cf_dict_get.restype = c_void_p
    cf_dict_get.argtypes = [c_void_p, c_void_p]
    cf_array_count = core.CFArrayGetCount
    cf_array_count.restype = ctypes.c_long
    cf_array_count.argtypes = [c_void_p]
    cf_array_get = core.CFArrayGetValueAtIndex
    cf_array_get.restype = c_void_p
    cf_array_get.argtypes = [c_void_p, ctypes.c_long]
    cf_string_get = core.CFStringGetCString
    cf_string_get.restype = ctypes.c_bool
    cf_string_get.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf_release = core.CFRelease
    cf_release.argtypes = [c_void_p]
    sec_copy = security.SecItemCopyMatching
    sec_copy.restype = c_int32
    sec_copy.argtypes = [c_void_p, ctypes.POINTER(c_void_p)]

    def _cfstr(value: str) -> int:
        return cf_string_create(None, value.encode("utf-8"), 0x08000100)

    def _constant(name: str) -> c_void_p:
        return c_void_p.in_dll(security, name)

    service = _cfstr(KEYRING_SERVICE)
    keys = (c_void_p * 5)(
        _constant("kSecClass"),
        _constant("kSecAttrService"),
        _constant("kSecMatchLimit"),
        _constant("kSecReturnAttributes"),
        _constant("kSecReturnData"),
    )
    values = (c_void_p * 5)(
        _constant("kSecClassGenericPassword"),
        service,
        _constant("kSecMatchLimitAll"),
        c_void_p.in_dll(core, "kCFBooleanTrue"),
        c_void_p.in_dll(core, "kCFBooleanFalse"),
    )
    query = cf_dict_create(
        None,
        keys,
        values,
        5,
        c_void_p.in_dll(core, "kCFTypeDictionaryKeyCallBacks"),
        c_void_p.in_dll(core, "kCFTypeDictionaryValueCallBacks"),
    )
    result = c_void_p()
    status = sec_copy(query, byref(result))
    cf_release(query)
    cf_release(service)
    if status == -25300:  # errSecItemNotFound
        return []
    if status != 0 or not result:
        return None
    found: list[str] = []
    account_key = _constant("kSecAttrAccount")
    try:
        for index in range(cf_array_count(result)):
            item = cf_array_get(result, index)
            account_ref = cf_dict_get(item, account_key)
            if not account_ref:
                continue
            buffer = ctypes.create_string_buffer(1024)
            if cf_string_get(account_ref, buffer, 1024, 0x08000100):
                account = buffer.value.decode("utf-8")
                if account:
                    found.append(account)
    finally:
        cf_release(result)
    return sorted(set(found))


def _enumerate_secret_service_usernames(backend: Any) -> list[str] | None:
    get_collection = getattr(backend, "get_preferred_collection", None)
    query = getattr(backend, "_query", None)
    if not callable(get_collection) or not callable(query):
        return None
    collection = get_collection()
    connection = getattr(collection, "connection", None)
    try:
        items = collection.search_items(query(KEYRING_SERVICE, None))
        scheme = getattr(backend, "schemes", {}).get(getattr(backend, "scheme", "default"), {})
        username_attr = scheme.get("username", "username")
        found: list[str] = []
        for item in items:
            unlock = getattr(backend, "unlock", None)
            if callable(unlock):
                unlock(item)
            attributes = item.get_attributes()
            username = attributes.get(username_attr) or attributes.get("username")
            if username:
                found.append(str(username))
        return sorted(set(found))
    finally:
        close = getattr(connection, "close", None)
        if callable(close):
            close()


def _enumerate_libsecret_usernames(backend: Any) -> list[str] | None:
    query = getattr(backend, "_query", None)
    schema = getattr(backend, "schema", None)
    if not callable(query) or schema is None:
        return None
    try:
        from gi.repository import Secret
    except (ImportError, ValueError):
        return None
    items = Secret.password_search_sync(
        schema,
        query(KEYRING_SERVICE, None),
        Secret.SearchFlags.UNLOCK,
        None,
    )
    found: list[str] = []
    for item in items or []:
        attributes = item.get_attributes() or {}
        username = attributes.get("username")
        if username:
            found.append(str(username))
    return sorted(set(found))

"""Move secret-like env, header, arg, and URL query values into the OS keychain.

Profiles, backups, and default unwrap output store keychain references.
Secret values stay in the keychain unless unwrap is asked to restore them.
A missing keychain fails closed and never falls back to a plaintext file.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mcptidy.config import URL_KEYS, ensure_mapping, locate_server_maps
from mcptidy.keychain import (
    KEYRING_SERVICE,
    KeychainUnavailable,
    assert_secure_keyring,
    delete_secret,
    get_secret,
    set_secret,
)

REF_PREFIX = "mcptidy-keychain:"
_ACCOUNT_PREFIX = "apikey:"
SECRET_INDEX_USER = "secret-index"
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
_EMBEDDED_REF_RE = re.compile(re.escape(REF_PREFIX) + r"[A-Za-z0-9._-]+:[A-Za-z0-9._:-]+")
_HEADER_ARG_FLAGS = frozenset({"header", "h"})
_SECRET_ARG_FLAGS = frozenset(
    {
        "api-key",
        "apikey",
        "api-token",
        "access-token",
        "refresh-token",
        "auth-token",
        "id-token",
        "token",
        "secret",
        "client-secret",
        "password",
        "passwd",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "key",
        "private-key",
    }
)
_PATH_SECRET_FLAGS = frozenset({"key", "private-key"})
_SECRET_QUERY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "api_token",
        "access_token",
        "refresh_token",
        "auth_token",
        "id_token",
        "token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "authorization",
        "auth",
        "bearer",
        "credential",
        "credentials",
        "key",
        "private_key",
    }
)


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


def _normalize_flag_name(flag: str) -> str:
    return str(flag).strip().lstrip("-").replace("_", "-").lower()


def _normalize_query_name(name: str) -> str:
    return str(name).strip().lower().replace("-", "_")


def looks_like_filesystem_path(value: str) -> bool:
    text = str(value).strip()
    if not text:
        return False
    if text.startswith(("/", "./", "../", "~/", "~\\", ".\\", "..\\")):
        return True
    if len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in {"\\", "/"}:
        return True
    if "\\" in text:
        return True
    if "/" in text and not text.startswith(("http://", "https://")):
        return True
    return False


def _contains_secret_ref(value: Any) -> bool:
    return isinstance(value, str) and REF_PREFIX in value


def is_secret_query_param(name: str, value: Any) -> bool:
    if value is None or is_keychain_ref(value) or _contains_secret_ref(value):
        return False
    text = str(value)
    if text == "":
        return False
    if _normalize_query_name(name) in _SECRET_QUERY_NAMES:
        return True
    return looks_like_secret_value(text)


def _header_arg_is_secret(header_value: str) -> bool:
    text = str(header_value).strip()
    if not text or is_keychain_ref(text) or _contains_secret_ref(text):
        return False
    name, sep, rest = text.partition(":")
    if sep:
        header_name = name.strip().lower()
        header_body = rest.strip()
        if header_name in _SECRET_HEADER_NAMES:
            return True
        if _SECRET_NAME_RE.search(name):
            return True
        return looks_like_secret_value(header_body) or looks_like_secret_value(text)
    return looks_like_secret_value(text)


def _secret_flag_takes_value(flag: str, value: str) -> bool:
    normalized = _normalize_flag_name(flag)
    if normalized not in _SECRET_ARG_FLAGS:
        return False
    if value == "" or is_keychain_ref(value) or _contains_secret_ref(value):
        return False
    if normalized in _PATH_SECRET_FLAGS and looks_like_filesystem_path(value) and not looks_like_secret_value(value):
        return False
    return True


def iter_arg_secret_slots(args: list[Any]) -> list[tuple[int, str, str]]:
    """Return (index, stored_value, replacement_template) for secret-like args.

    ``replacement_template`` uses ``{ref}`` for the keychain reference. Detection
    is conservative: ordinary flags such as ``--count`` and ``--prefix``, file
    paths, and non-secret headers stay unchanged.
    """

    slots: list[tuple[int, str, str]] = []
    index = 0
    length = len(args)
    while index < length:
        raw = args[index]
        text = str(raw)
        if is_keychain_ref(text) or _contains_secret_ref(text):
            index += 1
            continue
        if text.startswith("-") and text not in {"-", "--"}:
            flag, eq, attached = text.partition("=")
            normalized = _normalize_flag_name(flag)
            if eq:
                if normalized in _HEADER_ARG_FLAGS and _header_arg_is_secret(attached):
                    slots.append((index, attached, flag + "={ref}"))
                elif _secret_flag_takes_value(flag, attached):
                    slots.append((index, attached, flag + "={ref}"))
                elif looks_like_secret_value(attached):
                    slots.append((index, attached, flag + "={ref}"))
                index += 1
                continue
            takes_next = index + 1 < length and not str(args[index + 1]).startswith("-")
            if takes_next:
                nxt = str(args[index + 1])
                if normalized in _HEADER_ARG_FLAGS and _header_arg_is_secret(nxt):
                    slots.append((index + 1, nxt, "{ref}"))
                    index += 2
                    continue
                if _secret_flag_takes_value(flag, nxt):
                    slots.append((index + 1, nxt, "{ref}"))
                    index += 2
                    continue
            index += 1
            continue
        if looks_like_secret_value(text):
            slots.append((index, text, "{ref}"))
        index += 1
    return slots


def args_have_plaintext_secrets(args: Any) -> bool:
    if not isinstance(args, list):
        return False
    return bool(iter_arg_secret_slots(args))


def url_has_plaintext_secrets(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    query = urlsplit(url).query
    if not query:
        return False
    return any(is_secret_query_param(name, value) for name, value in parse_qsl(query, keep_blank_values=True))


def command_has_plaintext_secrets(command: Any) -> bool:
    return isinstance(command, list) and args_have_plaintext_secrets(command)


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
    if args_have_plaintext_secrets(raw.get("args")):
        return True
    if command_has_plaintext_secrets(raw.get("command")):
        return True
    for key in URL_KEYS:
        if url_has_plaintext_secrets(raw.get(key)):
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
    if is_keychain_ref(value) or _contains_secret_ref(value):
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
    remember_api_key_account(account)


def list_indexed_api_key_accounts() -> list[str]:
    raw = get_secret(SECRET_INDEX_USER)
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []
    accounts: list[str] = []
    seen: set[str] = set()
    for item in loaded:
        account = str(item)
        if not account.startswith(_ACCOUNT_PREFIX) or account in seen:
            continue
        seen.add(account)
        accounts.append(account)
    return accounts


def remember_api_key_account(account: str) -> None:
    if not account.startswith(_ACCOUNT_PREFIX):
        return
    accounts = list_indexed_api_key_accounts()
    if account in accounts:
        return
    accounts.append(account)
    set_secret(SECRET_INDEX_USER, json.dumps(accounts))


def forget_api_key_account(account: str) -> None:
    accounts = [item for item in list_indexed_api_key_accounts() if item != account]
    if accounts:
        set_secret(SECRET_INDEX_USER, json.dumps(accounts))
        return
    delete_secret(SECRET_INDEX_USER)


def replace_api_key_index(accounts: list[str]) -> None:
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in accounts:
        account = str(item)
        if not account.startswith(_ACCOUNT_PREFIX) or account in seen:
            continue
        seen.add(account)
        cleaned.append(account)
    if cleaned:
        set_secret(SECRET_INDEX_USER, json.dumps(cleaned))
        return
    delete_secret(SECRET_INDEX_USER)


def _store_and_ref(account: str, value: str, *, store: bool) -> str:
    if store:
        _store_secret(account, value)
    return make_keychain_ref(account)


def _redact_arg_list(
    args: list[Any],
    *,
    profile: str,
    server: str,
    field: str,
    store: bool,
) -> list[Any]:
    updated = list(args)
    for index, secret, template in iter_arg_secret_slots(updated):
        account = secret_account(profile, server, field, str(index))
        ref = _store_and_ref(account, secret, store=store)
        updated[index] = template.format(ref=ref)
    return updated


def redact_url_query_secrets(
    url: str,
    *,
    profile: str,
    server: str,
    store: bool,
) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    seen: dict[str, int] = {}
    rewritten: list[tuple[str, str]] = []
    changed = False
    for name, value in pairs:
        if not is_secret_query_param(name, value):
            rewritten.append((name, value))
            continue
        count = seen.get(name, 0) + 1
        seen[name] = count
        account_name = name if count == 1 else f"{name}_{count}"
        account = secret_account(profile, server, "url", account_name)
        rewritten.append((name, _store_and_ref(account, value, store=store)))
        changed = True
    if not changed:
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(rewritten, safe=":"), parts.fragment))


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
    args = redacted.get("args")
    if isinstance(args, list):
        redacted["args"] = _redact_arg_list(args, profile=profile, server=server, field="args", store=store)
    command = redacted.get("command")
    if isinstance(command, list):
        redacted["command"] = _redact_arg_list(
            command, profile=profile, server=server, field="command", store=store
        )
    for key in URL_KEYS:
        value = redacted.get(key)
        if isinstance(value, str) and value:
            redacted[key] = redact_url_query_secrets(value, profile=profile, server=server, store=store)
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


def supported_fastmcp_apikey_oauth_reader() -> Any:
    """Return a public fastmcp-apikey-oauth key reader, if that package exports one.

    ``get_api_key()`` is the in-process HTTP request helper, not a keychain read
    API for launcher-stored keys. The keychain helpers live in a private module
    and are not imported here.
    """

    try:
        import fastmcp_apikey_oauth as fao
    except ImportError:
        return None
    exported = set(getattr(fao, "__all__", ()) or ())
    for name in ("read_stored_api_key", "load_stored_api_key", "get_stored_api_key"):
        if name not in exported:
            continue
        reader = getattr(fao, name, None)
        if callable(reader):
            return reader
    return None


def apply_header_prefix(value: str, prefix: str | None) -> str:
    text = str(value)
    if not prefix:
        return text
    pref = str(prefix).strip()
    if not pref:
        return text
    stripped = text.strip()
    if stripped.lower().startswith(pref.lower() + " ") or stripped.lower() == pref.lower():
        return text
    return f"{pref} {stripped}"


def _header_prefix_for_auth(auth: dict[str, Any] | None, header_name: str) -> str | None:
    if not isinstance(auth, dict):
        return None
    credentials = auth.get("credentials")
    if isinstance(credentials, list):
        for item in credentials:
            if not isinstance(item, dict):
                continue
            if str(item.get("inject") or "") != "header":
                continue
            if str(item.get("name") or "").lower() != header_name.lower():
                continue
            prefix = item.get("prefix")
            return str(prefix) if prefix else None
    if str(auth.get("inject") or "") == "header" and str(auth.get("header") or "").lower() == header_name.lower():
        prefix = auth.get("header_prefix")
        return str(prefix) if prefix else None
    return None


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


def resolve_secret_text(value: Any) -> Any:
    """Resolve a full keychain reference or references embedded in a string."""

    if not isinstance(value, str) or REF_PREFIX not in value:
        return value
    if is_keychain_ref(value):
        return resolve_secret_value(value)

    def _replace(match: re.Match[str]) -> str:
        return str(resolve_secret_value(match.group(0)))

    return _EMBEDDED_REF_RE.sub(_replace, value)


def resolve_url_query_secrets(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        if REF_PREFIX in url:
            return str(resolve_secret_text(url))
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not any(REF_PREFIX in value for _name, value in pairs):
        return url
    resolved = [(name, str(resolve_secret_text(value))) for name, value in pairs]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(resolved, safe=":"), parts.fragment))


def resolve_server_secrets(raw: dict[str, Any]) -> dict[str, Any]:
    resolved = json.loads(json.dumps(raw))
    auth = resolved.get("auth") if isinstance(resolved.get("auth"), dict) else None
    for field, mapping in _iter_secret_maps(resolved):
        updated: dict[str, Any] = {}
        for name, value in mapping.items():
            resolved_value = resolve_secret_value(value)
            if field in {"headers", "envHttpHeaders"}:
                resolved_value = apply_header_prefix(
                    str(resolved_value),
                    _header_prefix_for_auth(auth, str(name)),
                )
            updated[name] = resolved_value
        resolved[field] = updated
    args = resolved.get("args")
    if isinstance(args, list):
        resolved["args"] = [resolve_secret_text(item) if isinstance(item, str) else item for item in args]
    command = resolved.get("command")
    if isinstance(command, list):
        resolved["command"] = [resolve_secret_text(item) if isinstance(item, str) else item for item in command]
    for key in URL_KEYS:
        value = resolved.get(key)
        if isinstance(value, str) and value:
            resolved[key] = resolve_url_query_secrets(value)
    if isinstance(auth, dict):
        _inject_auth_credentials(resolved, auth)
    return resolved


def _inject_auth_credentials(resolved: dict[str, Any], auth: dict[str, Any]) -> None:
    credentials = auth.get("credentials")
    if not isinstance(credentials, list):
        credentials = _credentials_from_launcher_auth(auth)
    for item in credentials:
        if not isinstance(item, dict):
            continue
        inject = str(item.get("inject") or "")
        name = str(item.get("name") or "")
        ref = item.get("ref")
        if not name or not is_keychain_ref(ref):
            continue
        value = resolve_secret_value(ref)
        if inject == "env":
            env = dict(resolved.get("env") or {})
            env[name] = value
            resolved["env"] = env
        elif inject == "header":
            headers = dict(resolved.get("headers") or {})
            headers[name] = apply_header_prefix(str(value), item.get("prefix"))
            resolved["headers"] = headers


def _credentials_from_launcher_auth(auth: dict[str, Any]) -> list[dict[str, Any]]:
    credentials: list[dict[str, Any]] = []
    if str(auth.get("inject") or "") == "env":
        for env_var in auth.get("env_vars") or []:
            credentials.append({"inject": "env", "name": str(env_var)})
    elif str(auth.get("inject") or "") == "header":
        header = str(auth.get("header") or "Authorization")
        credentials.append(
            {
                "inject": "header",
                "name": header,
                "prefix": auth.get("header_prefix"),
            }
        )
    return credentials


def annotate_server_credentials(
    server: str,
    raw: dict[str, Any],
    *,
    profile: str,
    launcher_auth: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write credential references for API-key env vars and headers. Never stores the key."""

    annotated = json.loads(json.dumps(raw))
    credentials: list[dict[str, Any]] = []
    if isinstance(launcher_auth, dict):
        if str(launcher_auth.get("inject") or "") == "env":
            env = dict(annotated.get("env") or {})
            for env_var in launcher_auth.get("env_vars") or []:
                name = str(env_var)
                if not is_keychain_ref(env.get(name)):
                    env[name] = make_keychain_ref(secret_account(profile, server, "env", name))
                credentials.append(
                    {
                        "inject": "env",
                        "name": name,
                        "ref": env[name],
                        "service": KEYRING_SERVICE,
                    }
                )
            annotated["env"] = env
        elif str(launcher_auth.get("inject") or "") == "header":
            header = str(launcher_auth.get("header") or "Authorization")
            headers = dict(annotated.get("headers") or annotated.get("envHttpHeaders") or {})
            if not is_keychain_ref(headers.get(header)):
                headers[header] = make_keychain_ref(secret_account(profile, server, "headers", header))
            annotated["headers"] = headers
            credentials.append(
                {
                    "inject": "header",
                    "name": header,
                    "ref": headers[header],
                    "service": KEYRING_SERVICE,
                    "prefix": launcher_auth.get("header_prefix"),
                }
            )
    for field, mapping in _iter_secret_maps(annotated):
        inject = "env" if field == "env" else "header"
        for name, value in mapping.items():
            if not is_keychain_ref(value):
                continue
            if any(item.get("inject") == inject and item.get("name") == str(name) for item in credentials):
                continue
            item = {
                "inject": inject,
                "name": str(name),
                "ref": value,
                "service": KEYRING_SERVICE,
            }
            if inject == "header":
                item["prefix"] = None
            credentials.append(item)
    if credentials:
        annotated["auth"] = {
            "kind": "api_key",
            "service": KEYRING_SERVICE,
            "credentials": credentials,
        }
        if isinstance(launcher_auth, dict) and launcher_auth.get("launcher_service"):
            annotated["auth"]["launcher_service"] = launcher_auth.get("launcher_service")
    return annotated


def annotate_wrapped_credentials(
    servers: dict[str, Any],
    *,
    profile: str,
    launcher_auth_by_server: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    annotated: dict[str, Any] = {}
    lookup = launcher_auth_by_server or {}
    for name, raw in servers.items():
        if isinstance(raw, dict):
            annotated[name] = annotate_server_credentials(
                str(name),
                raw,
                profile=profile,
                launcher_auth=lookup.get(str(name)),
            )
        else:
            annotated[name] = raw
    return annotated


def resolve_config_secrets(data: dict[str, Any]) -> dict[str, Any]:
    resolved = json.loads(json.dumps(data))
    for path, servers in locate_server_maps(resolved):
        mapping = ensure_mapping(resolved, path)
        for name, raw in list(servers.items()):
            if isinstance(raw, dict):
                mapping[name] = resolve_server_secrets(raw)
    return resolved


def restore_config_secrets(data: dict[str, Any]) -> dict[str, Any]:
    """Replace keychain references with stored values. Fail closed on any miss.

    Unlike ``resolve_config_secrets``, this keeps the original config shape: it
    does not inject launcher credentials or apply header prefixes. Every
    reference is resolved before the restored object is returned.
    """

    restored = json.loads(json.dumps(data))
    if payload_has_keychain_refs(restored):
        assert_secure_keyring()
    return _restore_secret_refs(restored)


def _restore_secret_refs(value: Any) -> Any:
    if is_keychain_ref(value):
        return resolve_secret_value(value)
    if isinstance(value, str) and (REF_PREFIX in value or "?" in value):
        if "://" in value:
            return resolve_url_query_secrets(value)
        if REF_PREFIX in value:
            return resolve_secret_text(value)
    if isinstance(value, dict):
        return {key: _restore_secret_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_secret_refs(item) for item in value]
    return value

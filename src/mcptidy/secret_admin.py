"""List, delete, and replace secrets stored by mcptidy. Values are never returned."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mcptidy.config import URL_KEYS, load_config, locate_server_maps
from mcptidy.keychain import (
    KEYRING_SERVICE,
    assert_secure_keyring,
    delete_secret,
    get_secret,
    list_usernames,
    secret_exists,
    set_secret,
)
from mcptidy.oauth_store import INDEX_USER, TARGET_PREFIX, KeyringOAuthStore
from mcptidy.paths import backups_dir, client_config_candidates, profiles_dir
from mcptidy.secrets import (
    REF_PREFIX,
    SECRET_INDEX_USER,
    SecretRefError,
    forget_api_key_account,
    is_keychain_ref,
    is_secret_field,
    is_secret_query_param,
    iter_arg_secret_slots,
    list_indexed_api_key_accounts,
    make_keychain_ref,
    parse_keychain_ref,
    remember_api_key_account,
    replace_api_key_index,
    secret_account,
)

_INTERNAL_ACCOUNTS = frozenset({SECRET_INDEX_USER, INDEX_USER, "oauth-keys"})
_OAUTH_KEYS_USER = "oauth-keys"
DELETE_ALL_CONFIRM = "delete-all"


class SecretAdminError(Exception):
    """A stored-secret operation could not be completed."""


def list_stored_secrets(*, profile: str | None = None, config_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return stored secret references. Secret values are omitted."""

    assert_secure_keyring()
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for account in _discover_api_key_accounts(profile=profile, config_path=config_path):
        if not secret_exists(account):
            continue
        remember_api_key_account(account)
        ref = make_keychain_ref(account)
        if ref in seen:
            continue
        seen.add(ref)
        records.append(
            {
                "kind": "api_key",
                "ref": ref,
                "account": account,
                "stored": True,
            }
        )
    store = KeyringOAuthStore()
    for target in store.list_targets():
        ref = f"oauth-target:{target}"
        if ref in seen:
            continue
        seen.add(ref)
        item: dict[str, Any] = {
            "kind": "oauth",
            "ref": target,
            "account": ref,
            "stored": True,
        }
        url = store.target_url(target)
        if url:
            item["url"] = url
        records.append(item)
    for key in _oauth_token_keys():
        account = f"oauth:{key}"
        if not secret_exists(account):
            continue
        ref = account
        if ref in seen:
            continue
        seen.add(ref)
        records.append(
            {
                "kind": "oauth_token",
                "ref": ref,
                "account": account,
                "stored": True,
            }
        )
    for account in _enumerated_mcptidy_accounts():
        if account in _INTERNAL_ACCOUNTS or account.startswith(TARGET_PREFIX) or account.startswith("apikey:"):
            continue
        if account.startswith("oauth:"):
            continue
        if not secret_exists(account):
            continue
        if account in seen:
            continue
        seen.add(account)
        records.append(
            {
                "kind": "other",
                "ref": account,
                "account": account,
                "stored": True,
            }
        )
    records.sort(key=lambda item: (str(item.get("kind") or ""), str(item.get("ref") or "")))
    return records


def public_secret_list(
    *,
    profile: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    secrets = list_stored_secrets(profile=profile, config_path=config_path)
    return {"secrets": secrets, "count": len(secrets)}


def delete_stored_secret(
    ref: str,
    *,
    profile: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Delete one stored secret. Profiles and mcp.json keep keychain references."""

    assert_secure_keyring()
    match = _resolve_secret(ref, profile=profile, config_path=config_path)
    kind = str(match["kind"])
    if kind == "oauth":
        store = KeyringOAuthStore()
        target = str(match["ref"])
        url = store.target_url(target)
        store.forget_target(target)
        cleared = store.forget_oauth_for_urls({url} if url else set())
        return {
            "deleted": True,
            "kind": "oauth",
            "ref": target,
            "cleared_oauth_secrets": len(cleared),
            "note": (
                "The OAuth session was removed from the OS keychain. "
                "mcp.json and profiles were not rewritten. "
                "Reconnect the server to store a new session."
            ),
        }
    account = str(match["account"])
    deleted = delete_secret(account)
    if kind == "api_key":
        forget_api_key_account(account)
    elif kind == "oauth_token":
        _forget_oauth_token_key(account.removeprefix("oauth:"))
    if not deleted:
        raise SecretAdminError(f"No stored secret matched {ref!r}.")
    return {
        "deleted": True,
        "kind": kind,
        "ref": match["ref"],
        "note": (
            "The secret was removed from the OS keychain. "
            "mcp.json and profiles still contain keychain references, not secret values. "
            "The server cannot authenticate until the secret is stored again."
        ),
    }


def delete_all_stored_secrets(
    *,
    confirm: bool,
    profile: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Delete every secret mcptidy stored. Requires an explicit confirmation."""

    if not confirm:
        raise SecretAdminError(
            "Refusing to delete all stored secrets without confirmation. "
            f"Pass --yes or confirm={DELETE_ALL_CONFIRM!r}."
        )
    assert_secure_keyring()
    listed = list_stored_secrets(profile=profile, config_path=config_path)
    accounts = set(_discover_api_key_accounts(profile=profile, config_path=config_path))
    accounts.update(_enumerated_mcptidy_accounts())
    accounts.update(_INTERNAL_ACCOUNTS)
    store = KeyringOAuthStore()
    for target in store.list_targets():
        accounts.add(f"{TARGET_PREFIX}{target}")
    for key in _oauth_token_keys():
        accounts.add(f"oauth:{key}")
    deleted_accounts = 0
    for account in sorted(accounts):
        if delete_secret(account):
            deleted_accounts += 1
    store.clear_all_oauth()
    replace_api_key_index([])
    remaining = list_stored_secrets(profile=profile, config_path=config_path)
    return {
        "deleted": True,
        "deleted_count": len(listed),
        "deleted_accounts": deleted_accounts,
        "remaining": len(remaining),
        "note": (
            "All mcptidy secrets were removed from the OS keychain. "
            "mcp.json and profiles still contain keychain references, not secret values. "
            "Servers cannot authenticate until the secrets are stored again."
        ),
    }


def update_stored_secret(
    ref: str,
    value: str,
    *,
    profile: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Replace one stored API-key secret. The new value is never returned."""

    assert_secure_keyring()
    secret = str(value)
    if secret == "":
        raise SecretAdminError("A replacement secret value is required.")
    match = _resolve_secret(ref, profile=profile, config_path=config_path)
    if str(match["kind"]) != "api_key":
        raise SecretAdminError(
            "Only stored API-key secrets can be replaced. "
            "Delete the OAuth session and connect again to store a new token."
        )
    account = str(match["account"])
    if not secret_exists(account):
        raise SecretAdminError(f"No stored secret matched {ref!r}.")
    set_secret(account, secret)
    stored = get_secret(account)
    if stored != secret:
        raise SecretAdminError(
            "OS keychain did not persist the secret. "
            "mcptidy will not store secrets in a plaintext file."
        )
    remember_api_key_account(account)
    return {
        "updated": True,
        "kind": "api_key",
        "ref": match["ref"],
        "note": "The stored secret was replaced in the OS keychain. The value is not shown.",
    }


def format_secret_table(secrets: list[dict[str, Any]]) -> str:
    if not secrets:
        return "No secrets stored by mcptidy in the OS keychain.\n"
    lines = ["kind\tref\tdetail"]
    for item in secrets:
        detail = str(item.get("url") or "stored")
        lines.append(f"{item.get('kind')}\t{item.get('ref')}\t{detail}")
    return "\n".join(lines) + "\n"


def _resolve_secret(
    ref: str,
    *,
    profile: str | None,
    config_path: str | Path | None,
) -> dict[str, Any]:
    wanted = str(ref or "").strip()
    if not wanted:
        raise SecretAdminError("A secret reference is required.")
    listed = list_stored_secrets(profile=profile, config_path=config_path)
    for item in listed:
        candidates = {
            str(item.get("ref") or ""),
            str(item.get("account") or ""),
        }
        if item.get("kind") == "api_key":
            candidates.add(str(item.get("account") or ""))
        if wanted in candidates:
            return item
    if is_keychain_ref(wanted):
        try:
            service, account = parse_keychain_ref(wanted)
        except SecretRefError as exc:
            raise SecretAdminError(str(exc)) from exc
        if service != KEYRING_SERVICE:
            raise SecretAdminError(
                f"Keychain reference {wanted!r} uses service {service!r}; "
                f"mcptidy only manages service {KEYRING_SERVICE!r}."
            )
        wanted = account
    if wanted.startswith("apikey:") and secret_exists(wanted):
        return {"kind": "api_key", "ref": make_keychain_ref(wanted), "account": wanted, "stored": True}
    store = KeyringOAuthStore()
    if wanted in store.list_targets() or store.target_url(wanted):
        return {"kind": "oauth", "ref": wanted, "account": f"{TARGET_PREFIX}{wanted}", "stored": True}
    if wanted.startswith("oauth:") and secret_exists(wanted):
        return {"kind": "oauth_token", "ref": wanted, "account": wanted, "stored": True}
    raise SecretAdminError(f"No stored secret matched {ref!r}.")


def _discover_api_key_accounts(
    *,
    profile: str | None,
    config_path: str | Path | None,
) -> list[str]:
    found: set[str] = set(list_indexed_api_key_accounts())
    found.update(account for account in _enumerated_mcptidy_accounts() if account.startswith("apikey:"))
    profiles = _profile_names(profile)
    blobs = _secret_source_blobs(config_path=config_path)
    for blob in blobs:
        _collect_refs(blob, found)
        for profile_name in profiles:
            _reconstruct_accounts(blob, profile_name, found)
    return sorted(found)


def _enumerated_mcptidy_accounts() -> list[str]:
    listed = list_usernames()
    if not listed:
        return []
    return [str(item) for item in listed if item]


def _profile_names(profile: str | None) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        text = str(name).strip()
        if not text or text in seen:
            return
        seen.add(text)
        names.append(text)

    if profile:
        _add(profile)
    _add("default")
    directory = profiles_dir()
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            _add(path.stem)
    return names


def _secret_source_blobs(*, config_path: str | Path | None) -> list[Any]:
    blobs: list[Any] = []
    for directory in (profiles_dir(), backups_dir()):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            loaded = _read_json(path)
            if loaded is not None:
                blobs.append(loaded)
    paths: list[Path] = []
    if config_path:
        paths.append(Path(config_path).expanduser())
    else:
        for _client, path in client_config_candidates():
            paths.append(path)
    seen: set[Path] = set()
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        loaded = _read_json(path)
        if loaded is not None:
            blobs.append(loaded)
            try:
                config = load_config(path)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            blobs.append({name: spec.source_raw or spec.raw for name, spec in config.servers.items()})
    return blobs


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _add_ref_account(ref: str, found: set[str]) -> None:
    try:
        service, account = parse_keychain_ref(ref)
    except SecretRefError:
        return
    if service == KEYRING_SERVICE and account.startswith("apikey:"):
        found.add(account)


def _collect_refs(value: Any, found: set[str]) -> None:
    if is_keychain_ref(value):
        _add_ref_account(str(value), found)
        return
    if isinstance(value, str) and REF_PREFIX in value:
        start = 0
        while True:
            index = value.find(REF_PREFIX, start)
            if index < 0:
                break
            rest = value[index:]
            end = len(rest)
            for offset, char in enumerate(rest):
                if offset > 0 and char in " \t\r\n&\"'":
                    end = offset
                    break
            _add_ref_account(rest[:end], found)
            start = index + max(end, len(REF_PREFIX))
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_refs(item, found)
        return
    if isinstance(value, list):
        for item in value:
            _collect_refs(item, found)


def _reconstruct_accounts(blob: Any, profile: str, found: set[str]) -> None:
    if not isinstance(blob, dict):
        return
    mappings: list[tuple[str, dict[str, Any]]] = []
    if any(key in blob for key in ("original", "wrapped_servers", "launcher_servers")):
        original = blob.get("original")
        if isinstance(original, dict):
            for _path, servers in locate_server_maps(original):
                for name, raw in servers.items():
                    if isinstance(raw, dict):
                        mappings.append((str(name), raw))
        for key in ("wrapped_servers", "launcher_servers"):
            servers = blob.get(key)
            if isinstance(servers, dict):
                for name, raw in servers.items():
                    if isinstance(raw, dict):
                        mappings.append((str(name), raw))
    else:
        try:
            maps = locate_server_maps(blob)
        except Exception:
            maps = []
        used_maps = False
        for _path, servers in maps:
            if not servers:
                continue
            used_maps = True
            for name, raw in servers.items():
                if isinstance(raw, dict):
                    mappings.append((str(name), raw))
        if not used_maps:
            for name, raw in blob.items():
                secret_fields = ("env", "headers", "envHttpHeaders", "auth", "args", "command", *URL_KEYS)
                if isinstance(raw, dict) and any(field in raw for field in secret_fields):
                    mappings.append((str(name), raw))
    for server, raw in mappings:
        _reconstruct_server_accounts(profile, server, raw, found)


def _reconstruct_server_accounts(profile: str, server: str, raw: dict[str, Any], found: set[str]) -> None:
    for field in ("env", "headers", "envHttpHeaders"):
        mapping = raw.get(field)
        if not isinstance(mapping, dict):
            continue
        store_field = "env" if field == "env" else "headers"
        for name, value in mapping.items():
            if is_keychain_ref(value) or is_secret_field(store_field, str(name), value):
                found.add(secret_account(profile, server, store_field, str(name)))
    args = raw.get("args")
    if isinstance(args, list):
        for index, _secret, _template in iter_arg_secret_slots(args):
            found.add(secret_account(profile, server, "args", str(index)))
        _collect_refs(args, found)
    command = raw.get("command")
    if isinstance(command, list):
        for index, _secret, _template in iter_arg_secret_slots(command):
            found.add(secret_account(profile, server, "command", str(index)))
        _collect_refs(command, found)
    for key in URL_KEYS:
        url = raw.get(key)
        if not isinstance(url, str) or not url:
            continue
        _collect_refs(url, found)
        seen: dict[str, int] = {}
        for name, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
            if not is_secret_query_param(name, value) and "mcptidy-keychain:" not in str(value):
                continue
            count = seen.get(name, 0) + 1
            seen[name] = count
            account_name = name if count == 1 else f"{name}_{count}"
            found.add(secret_account(profile, server, "url", account_name))
    auth = raw.get("auth")
    if not isinstance(auth, dict):
        return
    credentials = auth.get("credentials")
    if isinstance(credentials, list):
        for item in credentials:
            if not isinstance(item, dict):
                continue
            inject = str(item.get("inject") or "")
            name = str(item.get("name") or "")
            if not name:
                continue
            field = "env" if inject == "env" else "headers"
            found.add(secret_account(profile, server, field, name))
            ref = item.get("ref")
            if is_keychain_ref(ref):
                _collect_refs(ref, found)
    elif str(auth.get("inject") or "") == "env":
        for env_var in auth.get("env_vars") or []:
            found.add(secret_account(profile, server, "env", str(env_var)))
    elif str(auth.get("inject") or "") == "header":
        header = str(auth.get("header") or "Authorization")
        found.add(secret_account(profile, server, "headers", header))


def _oauth_token_keys() -> list[str]:
    raw = get_secret(_OAUTH_KEYS_USER)
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []
    return [str(item) for item in loaded]


def _forget_oauth_token_key(key: str) -> None:
    keys = [item for item in _oauth_token_keys() if item != key]
    if keys:
        set_secret(_OAUTH_KEYS_USER, json.dumps(keys))
        return
    delete_secret(_OAUTH_KEYS_USER)

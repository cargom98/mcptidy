"""Wrap noisy MCP servers behind a single mcptidy stdio entry, and unwrap."""

from __future__ import annotations

import difflib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcptidy import __version__
from mcptidy.config import (
    McpConfig,
    ensure_mapping,
    get_mapping,
    is_mcptidy_entry,
    load_config,
    resolve_config,
)
from mcptidy.paths import (
    backups_dir,
    path_is_under,
    profile_path,
    refuse_symlink,
    write_config_file,
    write_private_file,
)
from mcptidy.secrets import (
    annotate_wrapped_credentials,
    config_has_plaintext_secrets,
    payload_has_keychain_refs,
    payload_has_plaintext_secrets,
    redact_config_secrets,
    redact_server_mapping,
    require_keychain_for_secrets,
    restore_config_secrets,
)
from mcptidy.tokens import count_payload_tokens

DEFAULT_MIN_TOOLS = 15
DEFAULT_PROFILE = "default"
DEFAULT_REQUIRE_SEARCH = True
DEFAULT_MONITOR = True
DEFAULT_SEARCH_MODE = "hybrid"
SEARCH_MODES = ("bm25", "hybrid")
_PIN_VERSION = re.compile(r"^[0-9][A-Za-z0-9._+-]*$")


def parse_name_list(value: str | None) -> set[str]:
    if not value:
        return set()
    return {part.strip() for part in value.split(",") if part.strip()}


def select_servers(
    config: McpConfig,
    *,
    min_tools: int,
    only: set[str],
    exclude: set[str],
    tool_counts: dict[str, int] | None = None,
    keep_unselected: bool = True,
) -> tuple[list[str], list[str], dict[str, str]]:
    wrapped: list[str] = []
    kept: list[str] = []
    reasons: dict[str, str] = {}
    for name, spec in config.servers.items():
        if is_mcptidy_entry(name, spec):
            kept.append(name)
            reasons[name] = "already the mcptidy gateway entry"
            continue
        if name in exclude:
            kept.append(name)
            reasons[name] = "excluded by --exclude"
            continue
        if only and name not in only:
            if keep_unselected:
                kept.append(name)
                reasons[name] = "not listed in --only"
            else:
                reasons[name] = "not enabled in the saved setup selection"
            continue
        count = None if tool_counts is None else tool_counts.get(name)
        if only:
            wrapped.append(name)
            continue
        if count is None:
            # Without a live count, wrap servers unless they were excluded.
            # Callers that care about --min-tools pass tool_counts.
            wrapped.append(name)
            continue
        if count >= min_tools:
            wrapped.append(name)
        else:
            kept.append(name)
            reasons[name] = f"{count} tools is below min-tools={min_tools}"
    return wrapped, kept, reasons


def _normalize_mode(mode: str | None) -> str:
    if mode in SEARCH_MODES:
        return mode
    return DEFAULT_SEARCH_MODE


def normalize_pin_version(value: str) -> str:
    text = str(value).strip()
    if text.lower().startswith("mcptidy"):
        raise ValueError("--pin takes a version such as 0.6.0, not a package requirement")
    if not text or not _PIN_VERSION.fullmatch(text):
        raise ValueError(f"Invalid --pin version {value!r}. Use a version such as 0.6.0")
    return text


def gateway_requirement(*, pin: bool = True, pin_version: str | None = None) -> str:
    """Return the uvx package token written into the generated gateway entry."""

    if pin_version is not None:
        return f"mcptidy=={normalize_pin_version(pin_version)}"
    if not pin:
        return "mcptidy"
    return f"mcptidy=={__version__}"


def mcptidy_server_entry(
    profile: str,
    *,
    require_search: bool = DEFAULT_REQUIRE_SEARCH,
    monitor: bool = DEFAULT_MONITOR,
    monitor_no_query: bool = False,
    mode: str = DEFAULT_SEARCH_MODE,
    pin: bool = True,
    pin_version: str | None = None,
) -> dict[str, Any]:
    args = [gateway_requirement(pin=pin, pin_version=pin_version), "serve", "--profile", profile]
    # Write the effective flags so generated mcp.json stays explicit. Older
    # configs that omit them still pick up serve's defaults.
    args.extend(["--mode", _normalize_mode(mode)])
    args.append("--require-search" if require_search else "--no-require-search")
    monitor_enabled = bool(monitor or monitor_no_query)
    args.append("--monitor" if monitor_enabled else "--no-monitor")
    if monitor_no_query:
        args.append("--monitor-no-query")
    return {"command": "uvx", "args": args}


def _server_path(config: McpConfig, name: str) -> tuple[str, ...]:
    return config.server_paths.get(name) or config.servers_path


def _mcptidy_target_path(config: McpConfig, wrapped_names: list[str]) -> tuple[str, ...]:
    paths = {_server_path(config, name) for name in wrapped_names}
    if paths and all(path[:1] == ("projects",) for path in paths) and len(paths) > 1:
        return ("mcpServers",)
    return config.servers_path


def format_kept_reasons(kept: list[str], reasons: dict[str, str]) -> str:
    lines = []
    for name in kept:
        reason = reasons.get(name) or "left unwrapped"
        lines.append(f"  {name}: {reason}")
    if not lines:
        return ""
    return "Left out:\n" + "\n".join(lines)


def _profile_missing_message(profile: str) -> str:
    return (
        f"This config already contains an mcptidy entry, but profile {profile!r} was not found. "
        "Run unwrap first, or restore that profile so wrap can add newly listed servers."
    )


def build_wrapped_config(
    config: McpConfig,
    wrapped_names: list[str],
    profile: str,
    *,
    require_search: bool = DEFAULT_REQUIRE_SEARCH,
    monitor: bool = DEFAULT_MONITOR,
    monitor_no_query: bool = False,
    mode: str = DEFAULT_SEARCH_MODE,
    drop_names: list[str] | None = None,
    pin: bool = True,
    pin_version: str | None = None,
) -> dict[str, Any]:
    new_data = json.loads(json.dumps(config.data))
    for name in [*wrapped_names, *(drop_names or [])]:
        path = _server_path(config, name)
        servers = dict(get_mapping(new_data, path) or {})
        servers.pop(name, None)
        ensure_mapping(new_data, path).clear()
        ensure_mapping(new_data, path).update(servers)
    target = _mcptidy_target_path(config, [*wrapped_names, *(drop_names or [])])
    servers = dict(get_mapping(new_data, target) or {})
    servers["mcptidy"] = mcptidy_server_entry(
        profile,
        require_search=require_search,
        monitor=monitor,
        monitor_no_query=monitor_no_query,
        mode=mode,
        pin=pin,
        pin_version=pin_version,
    )
    ensure_mapping(new_data, target).clear()
    ensure_mapping(new_data, target).update(servers)
    return new_data


def render_diff(before: str, after: str, path: Path) -> str:
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=str(path),
        tofile=str(path) + " (wrapped)",
    )
    return "".join(diff)


def save_profile(profile: str, payload: dict[str, Any]) -> Path:
    path = profile_path(profile)
    write_private_file(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return path


def _clean_name_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    names: list[str] = []
    seen: set[str] = set()
    for item in value:
        name = str(item).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _clean_enabled_tools(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, list[str]] = {}
    for server, tools in value.items():
        name = str(server).strip()
        if not name:
            continue
        cleaned[name] = _clean_name_list(tools if isinstance(tools, list) else [])
    return cleaned


def selection_fields_from_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    fields: dict[str, Any] = {}
    if "enabled_servers" in payload:
        fields["enabled_servers"] = _clean_name_list(payload.get("enabled_servers"))
    if "enabled_tools" in payload:
        fields["enabled_tools"] = _clean_enabled_tools(payload.get("enabled_tools"))
    if "server_tools" in payload and isinstance(payload.get("server_tools"), dict):
        fields["server_tools"] = payload["server_tools"]
    if payload.get("selection_saved"):
        fields["selection_saved"] = True
    return fields


def merge_selection_fields(
    payload: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
    enabled_servers: list[str] | None = None,
    enabled_tools: dict[str, list[str]] | None = None,
    server_tools: dict[str, Any] | None = None,
    selection_saved: bool | None = None,
) -> dict[str, Any]:
    merged = dict(payload)
    source = existing if isinstance(existing, dict) else {}
    if enabled_servers is not None:
        merged["enabled_servers"] = _clean_name_list(enabled_servers)
    elif "enabled_servers" in source:
        merged["enabled_servers"] = _clean_name_list(source.get("enabled_servers"))
    if enabled_tools is not None:
        merged["enabled_tools"] = _clean_enabled_tools(enabled_tools)
    elif "enabled_tools" in source:
        merged["enabled_tools"] = _clean_enabled_tools(source.get("enabled_tools"))
    if server_tools is not None:
        merged["server_tools"] = server_tools
    elif isinstance(source.get("server_tools"), dict):
        merged["server_tools"] = source["server_tools"]
    if selection_saved is True or source.get("selection_saved"):
        merged["selection_saved"] = True
    return merged


def load_profile(profile: str) -> dict[str, Any]:
    path = profile_path(profile)
    if not path.is_file():
        raise FileNotFoundError(f"Profile not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Profile {path} is not a JSON object")
    return data


def backup_config(config: McpConfig, text: str | None = None) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    unique = uuid.uuid4().hex[:8]
    dest = backups_dir() / f"{stamp}-{unique}-{config.path.name}"
    write_private_file(dest, text if text is not None else config.path.read_text(encoding="utf-8"))
    return dest


def _dumps_config(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def vault_profile_secrets(
    *,
    profile: str,
    original: dict[str, Any],
    wrapped_servers: dict[str, Any],
    launcher_servers: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Store plaintext secrets in the OS keychain and return redacted copies."""

    require_keychain_for_secrets(original, wrapped_servers, launcher_servers)
    redacted_original = redact_config_secrets(original, profile=profile, store=True)
    redacted_wrapped = redact_server_mapping(wrapped_servers, profile=profile, store=True)
    redacted_launchers = redact_server_mapping(launcher_servers, profile=profile, store=True)
    return redacted_original, redacted_wrapped, redacted_launchers


def _launcher_auth_map(config: McpConfig, wrapped_names: list[str]) -> dict[str, dict[str, Any] | None]:
    found: dict[str, dict[str, Any] | None] = {}
    for name in wrapped_names:
        spec = config.servers.get(name)
        if spec is None or not spec.launcher:
            continue
        auth = spec.launcher.get("auth")
        found[name] = dict(auth) if isinstance(auth, dict) else None
    return found


def confined_backup_path(raw: Any) -> Path | None:
    """Return the backup file only when it resolves inside ``backups_dir()``."""

    if not raw:
        return None
    candidate = Path(str(raw)).expanduser()
    if candidate.is_symlink() or not path_is_under(candidate, backups_dir()):
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_file() or resolved.is_symlink():
        return None
    if not path_is_under(resolved, backups_dir()):
        return None
    return resolved


def _require_config_path(path: Path) -> Path:
    refuse_symlink(path, what="config")
    return path


async def count_tools_for_wrap(config: McpConfig) -> dict[str, int]:
    from mcptidy.upstream import UpstreamError, fetch_server_tools

    counts: dict[str, int] = {}
    for name, spec in config.servers.items():
        if is_mcptidy_entry(name, spec):
            continue
        try:
            # parse_server already replaced launcher entries with the inner server,
            # so this never starts a fastmcp-apikey-oauth process.
            indexed, _raw = await fetch_server_tools(spec, oauth=spec.is_http)
            counts[name] = len(indexed)
        except (UpstreamError, Exception):
            # If we cannot count, treat as large enough to wrap when selected.
            counts[name] = DEFAULT_MIN_TOOLS
    return counts


async def wrap_config(
    *,
    config_path: str | None,
    client: str | None,
    profile: str,
    min_tools: int,
    only: set[str],
    exclude: set[str],
    dry_run: bool,
    tool_counts: dict[str, int] | None = None,
    require_search: bool = DEFAULT_REQUIRE_SEARCH,
    monitor: bool = DEFAULT_MONITOR,
    monitor_no_query: bool = False,
    mode: str = DEFAULT_SEARCH_MODE,
    keep_unselected: bool = True,
    enabled_servers: list[str] | None = None,
    enabled_tools: dict[str, list[str]] | None = None,
    server_tools: dict[str, Any] | None = None,
    selection_saved: bool | None = None,
    pin: bool = True,
    pin_version: str | None = None,
) -> dict[str, Any]:
    if pin_version is not None:
        pin_version = normalize_pin_version(pin_version)
        pin = True
    config = resolve_config(config_path, client)
    _require_config_path(config.path)
    already_wrapped = any(is_mcptidy_entry(name, spec) for name, spec in config.servers.items())
    existing_profile: dict[str, Any] | None = None
    if already_wrapped:
        try:
            existing_profile = load_profile(profile)
        except FileNotFoundError as exc:
            raise RuntimeError(_profile_missing_message(profile)) from exc
    else:
        try:
            existing_profile = load_profile(profile)
        except FileNotFoundError:
            existing_profile = None
    counts = tool_counts
    if counts is None and not only:
        counts = await count_tools_for_wrap(config)
    wrapped, kept, reasons = select_servers(
        config,
        min_tools=min_tools,
        only=only,
        exclude=exclude,
        tool_counts=counts,
        keep_unselected=keep_unselected,
    )
    drop_names = [
        name
        for name, spec in config.servers.items()
        if not keep_unselected and name not in wrapped and not is_mcptidy_entry(name, spec)
    ]
    kept_visible = [name for name in kept if name != "mcptidy"]
    if not wrapped:
        detail = format_kept_reasons(kept, reasons)
        if already_wrapped:
            raise RuntimeError(
                "This config already contains an mcptidy entry and no newly listed servers met the wrap criteria. "
                "Run unwrap first if you want to rebuild the wrap from scratch."
                + (f"\n{detail}" if detail else "")
            )
        raise RuntimeError(
            f"No servers met the wrap criteria (min-tools={min_tools}). Nothing to change."
            + (f"\n{detail}" if detail else "")
        )
    monitor_enabled = bool(monitor or monitor_no_query)
    search_mode = _normalize_mode(mode)
    new_data = build_wrapped_config(
        config,
        wrapped,
        profile,
        require_search=require_search,
        monitor=monitor_enabled,
        monitor_no_query=monitor_no_query,
        mode=search_mode,
        drop_names=drop_names,
        pin=pin,
        pin_version=pin_version,
    )
    after = json.dumps(new_data, indent=2, ensure_ascii=False) + "\n"
    display_before = _dumps_config(redact_config_secrets(config.data, profile=profile, store=False))
    display_after_data = redact_config_secrets(new_data, profile=profile, store=False)
    display_after = _dumps_config(display_after_data)
    result = {
        "config": str(config.path),
        "profile": profile,
        "wrapped": wrapped,
        "kept": kept_visible,
        "kept_reasons": {name: reasons[name] for name in kept if name in reasons},
        "dry_run": dry_run,
        "diff": render_diff(display_before, display_after, config.path),
        "mcp_json": display_after_data if dry_run else new_data,
        "tool_counts": counts or {},
        "rewrapped": already_wrapped,
    }
    if dry_run:
        return result
    wrapped_servers = {name: dict(config.servers[name].raw) for name in wrapped}
    launcher_servers = {
        name: dict(config.servers[name].source_raw)
        for name in wrapped
        if config.servers[name].launcher
    }
    if already_wrapped and existing_profile is not None:
        previous_wrapped = existing_profile.get("wrapped_servers") or {}
        if isinstance(previous_wrapped, dict):
            merged = dict(previous_wrapped)
            merged.update(wrapped_servers)
            wrapped_servers = merged
        previous_launchers = existing_profile.get("launcher_servers") or {}
        if isinstance(previous_launchers, dict):
            merged_launchers = dict(previous_launchers)
            merged_launchers.update(launcher_servers)
            launcher_servers = merged_launchers
        original = existing_profile.get("original")
        if not isinstance(original, dict):
            original = config.data
        else:
            original = json.loads(json.dumps(original))
            for name in wrapped:
                path = _server_path(config, name)
                mapping = ensure_mapping(original, path)
                mapping[name] = dict(config.servers[name].source_raw or config.servers[name].raw)
        original, wrapped_servers, launcher_servers = vault_profile_secrets(
            profile=profile,
            original=original,
            wrapped_servers=wrapped_servers,
            launcher_servers=launcher_servers,
        )
        wrapped_servers = annotate_wrapped_credentials(
            wrapped_servers,
            profile=profile,
            launcher_auth_by_server=_launcher_auth_map(config, wrapped),
        )
        require_keychain_for_secrets(config.data)
        backup = backup_config(
            config,
            _dumps_config(redact_config_secrets(config.data, profile=profile, store=True)),
        )
        payload = dict(existing_profile)
        payload.update(
            {
                "backup_path": str(backup),
                "original": original,
                "wrapped_servers": wrapped_servers,
                "launcher_servers": launcher_servers,
                "kept_servers": kept_visible,
                "min_tools": min_tools,
                "require_search": require_search,
                "monitor": monitor_enabled,
                "monitor_no_query": bool(monitor_no_query),
                "mode": search_mode,
                "servers_key": config.servers_key,
                "servers_path": list(config.servers_path),
            }
        )
        payload = merge_selection_fields(
            payload,
            existing=existing_profile,
            enabled_servers=enabled_servers,
            enabled_tools=enabled_tools,
            server_tools=server_tools,
            selection_saved=selection_saved,
        )
        save_profile(profile, payload)
        write_config_file(config.path, after)
        result["backup_path"] = str(backup)
        result["profile_path"] = str(profile_path(profile))
        return result
    original, wrapped_servers, launcher_servers = vault_profile_secrets(
        profile=profile,
        original=config.data,
        wrapped_servers=wrapped_servers,
        launcher_servers=launcher_servers,
    )
    wrapped_servers = annotate_wrapped_credentials(
        wrapped_servers,
        profile=profile,
        launcher_auth_by_server=_launcher_auth_map(config, wrapped),
    )
    backup = backup_config(config, _dumps_config(original))
    payload = {
        "name": profile,
        "config_path": str(config.path.resolve()),
        "servers_key": config.servers_key,
        "servers_path": list(config.servers_path),
        "client": config.client,
        "created_at": datetime.now(UTC).isoformat(),
        "backup_path": str(backup),
        "original": original,
        "wrapped_servers": wrapped_servers,
        "launcher_servers": launcher_servers,
        "kept_servers": result["kept"],
        "min_tools": min_tools,
        "require_search": require_search,
        "monitor": monitor_enabled,
        "monitor_no_query": bool(monitor_no_query),
        "mode": search_mode,
    }
    payload = merge_selection_fields(
        payload,
        existing=existing_profile,
        enabled_servers=enabled_servers,
        enabled_tools=enabled_tools,
        server_tools=server_tools,
        selection_saved=selection_saved,
    )
    save_profile(profile, payload)
    write_config_file(config.path, after)
    result["backup_path"] = str(backup)
    result["profile_path"] = str(profile_path(profile))
    return result


def unwrap_config(
    *,
    config_path: str | None,
    client: str | None,
    profile: str,
    restore_secrets: bool = False,
) -> dict[str, Any]:
    payload = load_profile(profile)
    original = payload.get("original")
    backup_file = confined_backup_path(payload.get("backup_path"))
    if not isinstance(original, dict):
        if backup_file is not None:
            original = json.loads(backup_file.read_text(encoding="utf-8"))
        else:
            raise RuntimeError("Profile is missing the original config and backup")
    secrets_restored = False
    if restore_secrets:
        # Resolve every keychain reference before touching mcp.json. A missing
        # keychain or secret raises here and leaves the current config unchanged.
        if payload_has_keychain_refs(original):
            original = restore_config_secrets(original)
            secrets_restored = True
        elif config_has_plaintext_secrets(original):
            secrets_restored = True
    else:
        # Never restore plaintext secrets into mcp.json. Older profiles may still
        # hold secret values; move those into the keychain and write references.
        if config_has_plaintext_secrets(original) or payload_has_plaintext_secrets(payload):
            require_keychain_for_secrets(original, payload)
            original = redact_config_secrets(original, profile=profile, store=True)
    target = Path(config_path).expanduser() if config_path else Path(payload["config_path"])
    if not target.is_file() and config_path is None:
        # Fall back to detecting a current config if the original path moved.
        current = resolve_config(None, client)
        target = current.path
    _require_config_path(target)
    # Prefer the profile's stored original object over backup file contents.
    restored = json.dumps(original, indent=2, ensure_ascii=False) + "\n"
    write_config_file(target, restored)
    # Confirm the mcptidy entry is gone.
    loaded = load_config(target)
    if "mcptidy" in loaded.servers:
        data = loaded.data
        path = loaded.server_paths.get("mcptidy") or loaded.servers_path
        servers = dict(get_mapping(data, path) or {})
        servers.pop("mcptidy", None)
        mapping = ensure_mapping(data, path)
        mapping.clear()
        mapping.update(servers)
        write_config_file(target, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    restored_path = tuple(payload.get("servers_path") or ()) or (payload.get("servers_key") or "mcpServers",)
    restored_map = get_mapping(original, restored_path) or {}
    return {
        "config": str(target),
        "profile": profile,
        "restored_servers": list(restored_map.keys()),
        "secrets_as_references": payload_has_keychain_refs(original),
        "secrets_restored": secrets_restored,
    }


def estimate_wrap_savings(raw_tools: list[dict[str, Any]]) -> dict[str, Any]:
    before = count_payload_tokens({"tools": raw_tools})
    from mcptidy.tokens import projected_wrap_tokens

    after = projected_wrap_tokens()
    saved = max(0, before.tokens - after.tokens)
    return {
        "before_tokens": before.tokens,
        "after_tokens": after.tokens,
        "saved_tokens": saved,
        "tokenizer": before.tokenizer,
    }

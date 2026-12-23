"""Load and interpret MCP client config files (mcp.json and friends)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcptidy.paths import detect_config_path
from mcptidy.urls import validate_mcp_http_url

SERVER_MAP_KEYS = ("mcpServers", "servers")


@dataclass
class ServerSpec:
    name: str
    raw: dict[str, Any]
    transport: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_http(self) -> bool:
        return self.transport in {"http", "sse", "streamable-http", "streamable_http"}


@dataclass
class McpConfig:
    path: Path
    data: dict[str, Any]
    servers_key: str
    servers: dict[str, ServerSpec]
    client: str | None = None

    def dumps(self) -> str:
        return json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"


def _as_str_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def parse_server(name: str, raw: Any) -> ServerSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"Server {name!r} must be an object")
    url = raw.get("url") or raw.get("serverUrl") or raw.get("uri")
    command = raw.get("command")
    transport = str(raw.get("type") or raw.get("transport") or "").lower()
    headers = _as_str_dict(raw.get("headers") or raw.get("envHttpHeaders") or {})
    if url:
        if not transport:
            transport = "http"
        sanitized = validate_mcp_http_url(str(url), server_name=name)
        cleaned = dict(raw)
        for key in ("url", "serverUrl", "uri"):
            if key in cleaned and cleaned[key]:
                cleaned[key] = sanitized
        return ServerSpec(
            name=name,
            raw=cleaned,
            transport=transport if transport else "http",
            url=sanitized,
            headers=headers,
        )
    if not command:
        raise ValueError(f"Server {name!r} needs a command or url")
    args = raw.get("args") or []
    if not isinstance(args, list):
        raise ValueError(f"Server {name!r} args must be a list")
    env = raw.get("env")
    env_map = _as_str_dict(env) if isinstance(env, dict) else None
    cwd = raw.get("cwd")
    return ServerSpec(
        name=name,
        raw=dict(raw),
        transport="stdio",
        command=str(command),
        args=[str(a) for a in args],
        env=env_map,
        cwd=str(cwd) if cwd else None,
        headers=headers,
    )


def detect_servers_key(data: dict[str, Any]) -> str:
    for key in SERVER_MAP_KEYS:
        if isinstance(data.get(key), dict):
            return key
    # Empty or new files default to mcpServers, the most common shape.
    return "mcpServers"


def load_config(path: Path, client: str | None = None) -> McpConfig:
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    key = detect_servers_key(data)
    raw_servers = data.get(key) or {}
    if not isinstance(raw_servers, dict):
        raise ValueError(f"{path} field {key!r} must be an object")
    servers = {name: parse_server(name, raw) for name, raw in raw_servers.items()}
    return McpConfig(path=path, data=data, servers_key=key, servers=servers, client=client)


def resolve_config(config: str | Path | None, client: str | None) -> McpConfig:
    if config:
        path = Path(config).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
        return load_config(path, client=client)
    detected_client, path = detect_config_path(client)
    return load_config(path, client=detected_client)


def is_mcptidy_entry(name: str, spec: ServerSpec) -> bool:
    if name == "mcptidy":
        return True
    args = spec.args
    if spec.command and "mcptidy" in Path(spec.command).name and "serve" in args:
        return True
    if spec.command in {"uvx", "uvx.exe"} and args[:1] == ["mcptidy"] and "serve" in args:
        return True
    return False

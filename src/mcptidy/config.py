"""Load and interpret MCP client config files (mcp.json and friends)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcptidy.paths import detect_config_path
from mcptidy.urls import validate_mcp_http_url

SERVER_MAP_KEYS = ("mcpServers", "servers", "mcp_servers")
URL_KEYS = ("url", "serverUrl", "uri", "httpUrl")
_LAUNCHER_FLAGS_WITH_VALUE = {
    "--env-var",
    "--service",
    "--timeout",
    "--probe-timeout",
    "--header",
    "--header-prefix",
    "--from",
    "--with",
    "--python",
}
_LAUNCHER_FLAGS = {
    "--reset",
    "--no-browser",
    "--raw-header",
    "--offline",
    "--refresh",
}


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
    source_raw: dict[str, Any] = field(default_factory=dict)
    launcher: dict[str, Any] | None = None
    auth: dict[str, Any] | None = None

    @property
    def is_http(self) -> bool:
        return self.transport in {"http", "sse", "streamable-http", "streamable_http"}

    @property
    def is_launcher(self) -> bool:
        return self.launcher is not None


@dataclass
class McpConfig:
    path: Path
    data: dict[str, Any]
    servers_key: str
    servers: dict[str, ServerSpec]
    client: str | None = None
    servers_path: tuple[str, ...] = ("mcpServers",)
    server_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def dumps(self) -> str:
        return json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"


def _as_str_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def command_basename(command: str) -> str:
    text = str(command).replace("\\", "/").rstrip("/")
    return text.rsplit("/", 1)[-1]


_COMMAND_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1")
_PYTHON_COMMANDS = {"python", "python3", "py"}
_UVX_COMMANDS = {"uvx"}
_UV_COMMANDS = {"uv"}
_REQUIREMENT_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
# uvx options that take a separate value. Boolean flags are skipped by the leading "-".
_UVX_FLAGS_WITH_VALUE = {
    "--from",
    "--with",
    "--with-editable",
    "--with-requirements",
    "--constraints",
    "-c",
    "--build-constraints",
    "-b",
    "--overrides",
    "--python",
    "-p",
    "--index",
    "--default-index",
    "--index-url",
    "-i",
    "--extra-index-url",
    "--find-links",
    "-f",
    "--cache-dir",
    "--directory",
    "--project",
    "--config-file",
    "--color",
    "--allow-insecure-host",
    "--keyring-provider",
    "--link-mode",
    "--resolution",
    "--prerelease",
    "--fork-strategy",
    "--exclude-newer",
    "--python-preference",
    "--index-strategy",
}


def normalized_command_name(command: str) -> str:
    name = command_basename(command).lower()
    for suffix in _COMMAND_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    if name.startswith("python3."):
        return "python3"
    return name


def requirement_project_name(token: str) -> str | None:
    """Return the normalized project name from a uv/pip requirement or ``name@version`` token."""

    text = str(token).strip().strip("'\"")
    if not text or text.startswith("-"):
        return None
    match = _REQUIREMENT_NAME.match(text)
    if not match:
        return None
    return match.group(1).lower().replace("_", "-")


def is_mcptidy_requirement(token: str) -> bool:
    return requirement_project_name(token) == "mcptidy"


def _uvx_from_requirement(args: list[str]) -> str | None:
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--from" and index + 1 < len(args):
            return args[index + 1]
        if token.startswith("--from="):
            return token.split("=", 1)[1]
        index += 1
    return None


def _uvx_command_token(args: list[str]) -> str | None:
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return args[index + 1] if index + 1 < len(args) else None
        if token in _UVX_FLAGS_WITH_VALUE:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return None


def launches_mcptidy_serve(command: str, args: list[str]) -> bool:
    """True when this command line starts ``mcptidy serve``, including pinned uvx forms."""

    if "serve" not in args:
        return False
    command_name = normalized_command_name(command)
    if command_name == "mcptidy" or is_mcptidy_requirement(command_basename(command)):
        return True
    if command_name in _PYTHON_COMMANDS:
        if "-m" in args:
            module_at = args.index("-m")
            if module_at + 1 < len(args) and is_mcptidy_requirement(args[module_at + 1]):
                return True
        return False
    uvx_args = args
    if command_name in _UV_COMMANDS:
        if args[:2] == ["tool", "run"]:
            uvx_args = args[2:]
        elif args[:1] == ["x"]:
            uvx_args = args[1:]
        else:
            return False
    elif command_name not in _UVX_COMMANDS:
        return False
    from_requirement = _uvx_from_requirement(uvx_args)
    if from_requirement is not None:
        return is_mcptidy_requirement(from_requirement)
    command_token = _uvx_command_token(uvx_args)
    return bool(command_token) and is_mcptidy_requirement(command_token)


def _launcher_token(value: str) -> bool:
    name = command_basename(value).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if name.endswith(".cmd") or name.endswith(".bat"):
        name = name.rsplit(".", 1)[0]
    return name == "fastmcp-apikey-oauth" or name.startswith("fastmcp-apikey-oauth@") or name == "fastmcp_apikey_oauth"


def _first_url(raw: dict[str, Any]) -> Any:
    for key in URL_KEYS:
        value = raw.get(key)
        if value:
            return value
    return None


def _normalize_command(name: str, command: Any, args: Any) -> tuple[str, list[str]]:
    if args is None:
        args = []
    if not isinstance(args, list):
        raise ValueError(f"Server {name!r} args must be a list")
    arg_list = [str(item) for item in args]
    if isinstance(command, list):
        if not command:
            raise ValueError(f"Server {name!r} command list is empty")
        if not all(isinstance(part, str) and part.strip() for part in command):
            raise ValueError(f"Server {name!r} command list must contain non-empty strings")
        head, *rest = command
        return head, rest + arg_list
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"Server {name!r} command must be a string or a list of strings")
    return command, arg_list


def _skip_launcher_flags(tokens: list[str], start: int) -> int:
    index = start
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index
        if token in _LAUNCHER_FLAGS_WITH_VALUE:
            index += 2
            continue
        if token in _LAUNCHER_FLAGS or token.startswith("-"):
            index += 1
            continue
        return index
    return index


def _collect_launcher_credentials(tokens: list[str]) -> dict[str, Any]:
    """Read public launcher flags that name the env var, header, and keychain slug."""

    env_vars: list[str] = []
    service: str | None = None
    header: str | None = None
    header_prefix: str | None = None
    raw_header = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token == "--env-var" and index + 1 < len(tokens):
            env_vars.append(tokens[index + 1])
            index += 2
            continue
        if token == "--service" and index + 1 < len(tokens):
            service = tokens[index + 1]
            index += 2
            continue
        if token == "--header" and index + 1 < len(tokens):
            header = tokens[index + 1]
            index += 2
            continue
        if token == "--header-prefix" and index + 1 < len(tokens):
            header_prefix = tokens[index + 1]
            index += 2
            continue
        if token == "--raw-header":
            raw_header = True
            index += 1
            continue
        index += 1
    collected: dict[str, Any] = {}
    if env_vars:
        collected["env_vars"] = env_vars
    if service:
        collected["launcher_service"] = service
    if header:
        collected["header"] = header
    if header_prefix:
        collected["header_prefix"] = header_prefix
    if raw_header:
        collected["raw_header"] = True
    return collected


def parse_launcher_entry(name: str, command: str, args: list[str]) -> dict[str, Any] | None:
    """Return the inner server behind a fastmcp-apikey-oauth launcher, if this is one."""

    tokens = [command, *args]
    launcher_at = next((index for index, token in enumerate(tokens) if _launcher_token(token)), None)
    if launcher_at is None:
        # python -m fastmcp_apikey_oauth stdio ...
        if (
            command_basename(command).lower() in {"python", "python3", "python.exe", "py", "py.exe"}
            and len(args) >= 2
            and args[0] == "-m"
            and _launcher_token(args[1])
        ):
            launcher_at = 2
        else:
            return None
    rest = tokens[launcher_at + 1 :]
    sub_at = _skip_launcher_flags(rest, 0)
    if sub_at >= len(rest):
        raise ValueError(
            f"Server {name!r} looks like a fastmcp-apikey-oauth launcher but has no stdio or proxy target"
        )
    subcommand = rest[sub_at]
    credentials = _collect_launcher_credentials(rest)
    if subcommand == "stdio":
        after = rest[sub_at + 1 :]
        if "--" in after:
            inner_tokens = after[after.index("--") + 1 :]
        else:
            inner_at = _skip_launcher_flags(after, 0)
            inner_tokens = after[inner_at:]
        if not inner_tokens:
            raise ValueError(f"Server {name!r} fastmcp-apikey-oauth stdio launcher is missing the wrapped command")
        inner_command, *inner_args = inner_tokens
        parsed: dict[str, Any] = {"command": inner_command, "args": inner_args}
        if credentials.get("env_vars"):
            parsed["auth"] = {
                "kind": "api_key",
                "inject": "env",
                "env_vars": list(credentials["env_vars"]),
                "launcher_service": credentials.get("launcher_service"),
            }
        return parsed
    if subcommand == "proxy":
        after = rest[sub_at + 1 :]
        url_at = _skip_launcher_flags(after, 0)
        if url_at >= len(after) or after[url_at].startswith("-"):
            raise ValueError(f"Server {name!r} fastmcp-apikey-oauth proxy launcher is missing the server URL")
        header = str(credentials.get("header") or "Authorization")
        raw_header = bool(credentials.get("raw_header"))
        prefix = credentials.get("header_prefix")
        if prefix is None and header.lower() == "authorization" and not raw_header:
            prefix = "Bearer"
        parsed = {
            "url": after[url_at],
            "auth": {
                "kind": "api_key",
                "inject": "header",
                "header": header,
                "header_prefix": prefix,
                "raw_header": raw_header,
                "launcher_service": credentials.get("launcher_service"),
            },
        }
        return parsed
    raise ValueError(
        f"Server {name!r} looks like a fastmcp-apikey-oauth launcher but uses unsupported command {subcommand!r}"
    )


def parse_server(name: str, raw: Any) -> ServerSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"Server {name!r} must be an object")
    url = _first_url(raw)
    command = raw.get("command")
    transport = str(raw.get("type") or raw.get("transport") or "").lower()
    headers = _as_str_dict(raw.get("headers") or raw.get("envHttpHeaders") or {})
    source_raw = dict(raw)
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else None
    if url:
        if not transport:
            transport = "http"
        sanitized = validate_mcp_http_url(str(url), server_name=name)
        cleaned = dict(raw)
        for key in URL_KEYS:
            if key in cleaned and cleaned[key]:
                cleaned[key] = sanitized
        return ServerSpec(
            name=name,
            raw=cleaned,
            transport=transport if transport else "http",
            url=sanitized,
            headers=headers,
            source_raw=source_raw,
            auth=auth,
        )
    if command is None or command == "":
        raise ValueError(f"Server {name!r} needs a command or url")
    command_text, args = _normalize_command(name, command, raw.get("args") or [])
    env = raw.get("env")
    env_map = _as_str_dict(env) if isinstance(env, dict) else None
    cwd = raw.get("cwd")
    launcher = parse_launcher_entry(name, command_text, args)
    if launcher is not None:
        inner_raw = dict(launcher)
        if env_map:
            inner_raw["env"] = env_map
        if cwd:
            inner_raw["cwd"] = cwd
        inner = parse_server(name, inner_raw)
        inner.source_raw = source_raw
        inner.launcher = {
            "kind": "proxy" if inner.is_http else "stdio",
            "command": command_text,
            "args": args,
            "auth": launcher.get("auth"),
        }
        if launcher.get("auth") and inner.auth is None:
            inner.auth = dict(launcher["auth"])
        if headers and inner.is_http and not inner.headers:
            inner.headers = headers
        return inner
    stored = dict(raw)
    stored["command"] = command_text
    stored["args"] = args
    return ServerSpec(
        name=name,
        raw=stored,
        transport="stdio",
        command=command_text,
        args=args,
        env=env_map,
        cwd=str(cwd) if cwd else None,
        headers=headers,
        source_raw=source_raw,
        auth=auth,
    )


def get_mapping(data: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any] | None:
    current: Any = data
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, dict) else None


def ensure_mapping(data: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any]:
    current: dict[str, Any] = data
    for key in path:
        nxt = current.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            current[key] = nxt
        current = nxt
    return current


def locate_server_maps(data: dict[str, Any]) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """Return every server map in detection order, skipping empty maps when another map has servers."""

    found: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    empty: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def _consider(path: tuple[str, ...], value: Any) -> None:
        if not isinstance(value, dict):
            return
        item = (path, value)
        if value:
            found.append(item)
        else:
            empty.append(item)

    for key in SERVER_MAP_KEYS:
        _consider((key,), data.get(key))
    mcp = data.get("mcp")
    if isinstance(mcp, dict):
        _consider(("mcp", "servers"), mcp.get("servers"))
    projects = data.get("projects")
    if isinstance(projects, dict):
        for project_path, project in projects.items():
            if isinstance(project, dict):
                _consider(("projects", str(project_path), "mcpServers"), project.get("mcpServers"))
    if found:
        return found
    if empty:
        return empty[:1]
    return [(("mcpServers",), {})]


def detect_servers_key(data: dict[str, Any]) -> str:
    maps = locate_server_maps(data)
    return maps[0][0][-1]


def load_config(path: Path, client: str | None = None) -> McpConfig:
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    maps = locate_server_maps(data)
    servers: dict[str, ServerSpec] = {}
    server_paths: dict[str, tuple[str, ...]] = {}
    for map_path, raw_servers in maps:
        if not isinstance(raw_servers, dict):
            raise ValueError(f"{path} field {'.'.join(map_path)!r} must be an object")
        for name, raw in raw_servers.items():
            if name in servers:
                raise ValueError(f"Duplicate server name {name!r} in {path}")
            servers[name] = parse_server(name, raw)
            server_paths[name] = map_path
    primary = maps[0][0]
    return McpConfig(
        path=path,
        data=data,
        servers_key=primary[-1],
        servers=servers,
        client=client,
        servers_path=primary,
        server_paths=server_paths,
    )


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
    if spec.command and launches_mcptidy_serve(spec.command, spec.args):
        return True
    source = spec.source_raw or spec.raw
    source_command = source.get("command")
    source_args = source.get("args") if isinstance(source.get("args"), list) else []
    source_arg_list = [str(item) for item in source_args]
    if isinstance(source_command, list) and source_command:
        head, *rest = [str(part) for part in source_command]
        if launches_mcptidy_serve(head, rest + source_arg_list):
            return True
    elif isinstance(source_command, str) and launches_mcptidy_serve(source_command, source_arg_list):
        return True
    return False

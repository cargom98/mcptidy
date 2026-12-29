from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcptidy import __version__
from mcptidy.cli import main
from mcptidy.config import load_config, parse_server
from mcptidy.paths import profile_path
from mcptidy.wrap import wrap_config


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


def _launcher_stdio(python_cmd: str, inner: dict) -> dict:
    launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
    return {
        "command": python_cmd,
        "args": [
            str(launcher),
            "fastmcp-apikey-oauth",
            "stdio",
            "--env-var",
            "EXAMPLE_API_KEY",
            "--",
            inner["command"],
            *inner["args"],
        ],
    }


def _launcher_proxy(python_cmd: str, url: str) -> dict:
    launcher = Path(__file__).resolve().parent / "mock_setup_launcher.py"
    return {
        "command": python_cmd,
        "args": [
            str(launcher),
            "fastmcp-apikey-oauth",
            "proxy",
            url,
            "--header",
            "Authorization",
        ],
    }


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("payload", "servers_path"),
    [
        ({"mcpServers": {"noisy": {"command": "npx", "args": ["server"]}}}, ("mcpServers",)),
        ({"servers": {"noisy": {"command": "npx", "args": ["server"]}}}, ("servers",)),
        ({"mcp_servers": {"noisy": {"command": "npx", "args": ["server"]}}}, ("mcp_servers",)),
        ({"mcp": {"servers": {"noisy": {"command": "npx", "args": ["server"]}}}}, ("mcp", "servers")),
    ],
)
def test_load_config_reads_server_map_shapes(tmp_path, payload, servers_path):
    config_path = tmp_path / "mcp.json"
    _write(config_path, payload)
    loaded = load_config(config_path)
    assert "noisy" in loaded.servers
    assert loaded.servers_path == servers_path
    assert loaded.servers["noisy"].command == "npx"


def test_load_config_reads_claude_project_servers(tmp_path):
    config_path = tmp_path / "claude.json"
    project = str(tmp_path / "workspace")
    _write(
        config_path,
        {"projects": {project: {"mcpServers": {"noisy": {"command": "npx", "args": ["server"]}}}}},
    )
    loaded = load_config(config_path)
    assert "noisy" in loaded.servers
    assert loaded.servers_path == ("projects", project, "mcpServers")


@pytest.mark.parametrize("url_key", ["url", "serverUrl", "uri", "httpUrl"])
def test_parse_server_reads_url_aliases(url_key):
    spec = parse_server("remote", {url_key: "https://mcp.example.com/mcp"})
    assert spec.url == "https://mcp.example.com/mcp"
    assert spec.is_http


def test_parse_server_accepts_list_command():
    spec = parse_server("noisy", {"command": ["npx", "-y", "firecrawl-mcp"], "args": ["--stdio"]})
    assert spec.command == "npx"
    assert spec.args == ["-y", "firecrawl-mcp", "--stdio"]
    assert spec.raw["command"] == "npx"


def test_parse_server_rejects_empty_list_command():
    with pytest.raises(ValueError, match="command list is empty"):
        parse_server("noisy", {"command": []})


def test_parse_server_recognizes_stdio_and_proxy_launchers():
    stdio = parse_server(
        "firecrawl",
        {
            "command": "uvx",
            "args": [
                "fastmcp-apikey-oauth@0.14.0",
                "stdio",
                "--env-var",
                "FIRECRAWL_API_KEY",
                "--",
                "npx",
                "-y",
                "firecrawl-mcp",
            ],
        },
    )
    assert stdio.is_launcher
    assert stdio.command == "npx"
    assert stdio.args == ["-y", "firecrawl-mcp"]
    assert stdio.source_raw["command"] == "uvx"

    proxy = parse_server(
        "catalog",
        {
            "command": "uvx",
            "args": [
                "fastmcp-apikey-oauth",
                "proxy",
                "https://mcp.example.com/mcp",
                "--header",
                "Authorization",
            ],
        },
    )
    assert proxy.is_launcher
    assert proxy.url == "https://mcp.example.com/mcp"
    assert proxy.is_http
    assert proxy.auth is not None
    assert proxy.auth["inject"] == "header"
    assert proxy.auth["header"] == "Authorization"
    assert proxy.auth["header_prefix"] == "Bearer"
    stdio_auth = parse_server(
        "firecrawl",
        {
            "command": "uvx",
            "args": [
                "fastmcp-apikey-oauth",
                "stdio",
                "--env-var",
                "FIRECRAWL_API_KEY",
                "--service",
                "firecrawl",
                "--",
                "npx",
                "-y",
                "firecrawl-mcp",
            ],
        },
    )
    assert stdio_auth.auth is not None
    assert stdio_auth.auth["env_vars"] == ["FIRECRAWL_API_KEY"]
    assert stdio_auth.auth["launcher_service"] == "firecrawl"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape",
    ["mcpServers", "servers", "mcp_servers", "mcp.servers", "projects", "httpUrl", "list-command"],
)
async def test_wrap_each_config_shape(tmp_path, mcptidy_home, python_cmd, shape):
    config = tmp_path / "mcp.json"
    noisy = _stdio_server(python_cmd, 20, "noisy")
    tiny = _stdio_server(python_cmd, 2, "tiny")
    project = str(tmp_path / "workspace")
    if shape == "httpUrl":
        payload = {
            "mcpServers": {
                "remote": {"httpUrl": "https://mcp.example.com/mcp"},
                "tiny": tiny,
            }
        }
        counts = {"remote": 20, "tiny": 2}
        wrapped_name = "remote"
    elif shape == "list-command":
        payload = {
            "mcpServers": {
                "noisy": {"command": [noisy["command"], *noisy["args"]]},
                "tiny": tiny,
            }
        }
        counts = {"noisy": 20, "tiny": 2}
        wrapped_name = "noisy"
    elif shape == "mcp.servers":
        payload = {"mcp": {"servers": {"noisy": noisy, "tiny": tiny}}}
        counts = {"noisy": 20, "tiny": 2}
        wrapped_name = "noisy"
    elif shape == "projects":
        payload = {"projects": {project: {"mcpServers": {"noisy": noisy, "tiny": tiny}}}}
        counts = {"noisy": 20, "tiny": 2}
        wrapped_name = "noisy"
    else:
        payload = {shape: {"noisy": noisy, "tiny": tiny}}
        counts = {"noisy": 20, "tiny": 2}
        wrapped_name = "noisy"

    def servers_of(data: dict) -> dict:
        if shape == "mcp.servers":
            return data["mcp"]["servers"]
        if shape == "projects":
            return data["projects"][project]["mcpServers"]
        if shape in {"httpUrl", "list-command"}:
            return data["mcpServers"]
        return data[shape]
    _write(config, payload)
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="shapes",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts=counts,
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    servers = servers_of(wrapped)
    assert wrapped_name not in servers
    assert "tiny" in servers
    assert "mcptidy" in servers
    assert result["kept"] == ["tiny"]
    assert "below min-tools=15" in result["kept_reasons"]["tiny"]


@pytest.mark.asyncio
async def test_list_command_server_starts_during_live_wrap(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    noisy = _stdio_server(python_cmd, 18, "listed")
    _write(config, {"mcpServers": {"noisy": {"command": [noisy["command"], *noisy["args"]]}}})
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="listed",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
    )
    assert result["wrapped"] == ["noisy"]
    assert result["tool_counts"]["noisy"] >= 18
    profile = json.loads(profile_path("listed").read_text(encoding="utf-8"))
    assert profile["wrapped_servers"]["noisy"]["command"] == python_cmd
    assert isinstance(profile["wrapped_servers"]["noisy"]["command"], str)


@pytest.mark.asyncio
async def test_setup_mode_launcher_is_counted_by_inner_server(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    inner = _stdio_server(python_cmd, 18, "inner")
    _write(
        config,
        {
            "mcpServers": {
                "firecrawl": _launcher_stdio(python_cmd, inner),
                "tiny": _stdio_server(python_cmd, 2, "tiny"),
            }
        },
    )
    loaded = load_config(config)
    assert loaded.servers["firecrawl"].is_launcher
    assert loaded.servers["firecrawl"].command == python_cmd
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="launcher",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=True,
    )
    assert result["wrapped"] == ["firecrawl"]
    assert result["tool_counts"]["firecrawl"] >= 18
    assert "tiny" in result["kept"]
    profile_servers = result["mcp_json"]["mcpServers"]
    assert "firecrawl" not in profile_servers
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="launcher",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
    )
    saved = json.loads(profile_path("launcher").read_text(encoding="utf-8"))
    stored = saved["wrapped_servers"]["firecrawl"]
    assert stored["command"] == python_cmd
    assert "fastmcp-apikey-oauth" not in stored.get("args", [])
    assert "mock_setup_launcher.py" not in json.dumps(stored)
    assert "firecrawl" in saved["launcher_servers"]
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" in wrapped["mcpServers"]
    serve_args = wrapped["mcpServers"]["mcptidy"]["args"]
    assert serve_args[:2] == [f"mcptidy=={__version__}", "serve"]


@pytest.mark.asyncio
async def test_proxy_launcher_is_recognized_without_starting_launcher(tmp_path, python_cmd):
    config = tmp_path / "mcp.json"
    _write(config, {"mcpServers": {"catalog": _launcher_proxy(python_cmd, "https://mcp.example.com/mcp")}})
    loaded = load_config(config)
    spec = loaded.servers["catalog"]
    assert spec.is_launcher
    assert spec.url == "https://mcp.example.com/mcp"
    assert spec.command is None


def test_cli_wrap_dry_run_names_left_out_reasons(tmp_path, mcptidy_home, python_cmd, capsys, monkeypatch):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "noisy": _stdio_server(python_cmd, 18, "noisy"),
                "tiny": _stdio_server(python_cmd, 2, "tiny"),
            }
        },
    )

    async def _counts(_config):
        return {"noisy": 20, "tiny": 2}

    monkeypatch.setattr("mcptidy.wrap.count_tools_for_wrap", _counts)
    code = main(["wrap", "--config", str(config), "--dry-run"])
    captured = capsys.readouterr()
    assert code == 0
    assert "Left out:" in captured.out
    assert "tiny: 2 tools is below min-tools=15" in captured.out


@pytest.mark.asyncio
async def test_wrap_adds_new_servers_to_existing_wrap(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {
        "mcpServers": {
            "noisy": _stdio_server(python_cmd, 20, "noisy"),
            "tiny": _stdio_server(python_cmd, 2, "tiny"),
        }
    }
    _write(config, original)
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20, "tiny": 2},
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    wrapped["mcpServers"]["later"] = _stdio_server(python_cmd, 20, "later")
    _write(config, wrapped)
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"tiny": 2, "later": 20},
    )
    assert result["rewrapped"] is True
    assert result["wrapped"] == ["later"]
    data = json.loads(config.read_text(encoding="utf-8"))
    assert "later" not in data["mcpServers"]
    assert "tiny" in data["mcpServers"]
    assert "mcptidy" in data["mcpServers"]
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    assert "noisy" in profile["wrapped_servers"]
    assert "later" in profile["wrapped_servers"]
    assert "later" in profile["original"]["mcpServers"]


@pytest.mark.asyncio
async def test_wrap_existing_entry_without_profile_explains_unwrap(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    _write(
        config,
        {
            "mcpServers": {
                "mcptidy": {"command": "uvx", "args": ["mcptidy", "serve", "--profile", "default"]},
                "later": _stdio_server(python_cmd, 20, "later"),
            }
        },
    )
    with pytest.raises(RuntimeError, match="Run unwrap first"):
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="default",
            min_tools=15,
            only=set(),
            exclude=set(),
            dry_run=True,
            tool_counts={"later": 20},
        )

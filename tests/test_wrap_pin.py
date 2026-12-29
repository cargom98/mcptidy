from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcptidy import __version__
from mcptidy.cli import main
from mcptidy.config import is_mcptidy_entry, load_config, parse_server
from mcptidy.paths import profile_path
from mcptidy.wrap import gateway_requirement, mcptidy_server_entry, unwrap_config, wrap_config

PINNED = f"mcptidy=={__version__}"


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


async def _async_counts(counts):
    return counts


def test_gateway_requirement_defaults_to_running_version():
    assert gateway_requirement() == PINNED
    assert gateway_requirement(pin=False) == "mcptidy"
    assert gateway_requirement(pin_version="1.2.3") == "mcptidy==1.2.3"
    entry = mcptidy_server_entry("default")
    assert entry["command"] == "uvx"
    assert entry["args"][0] == PINNED


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("uvx", ["mcptidy", "serve", "--profile", "default"]),
        ("uvx", [PINNED, "serve", "--profile", "default"]),
        ("uvx", [f"mcptidy@{__version__}", "serve", "--profile", "default"]),
        ("uvx", ["mcptidy[fastmcp]", "serve", "--profile", "default"]),
        ("uvx", [f"mcptidy[fastmcp]=={__version__}", "serve", "--profile", "default"]),
        ("uvx", ["--from", PINNED, "mcptidy", "serve", "--profile", "default"]),
        ("uvx", ["--from", f"mcptidy[fastmcp]=={__version__}", "mcptidy", "serve", "--profile", "default"]),
        ("uvx.exe", [PINNED, "serve", "--profile", "default"]),
        ("uv", ["tool", "run", PINNED, "serve", "--profile", "default"]),
        ("mcptidy", ["serve", "--profile", "default"]),
        ("mcptidy.exe", ["serve", "--profile", "default"]),
        ("python", ["-m", "mcptidy", "serve", "--profile", "default"]),
        ("python3", ["-m", PINNED, "serve", "--profile", "default"]),
    ],
)
def test_detects_pinned_legacy_and_extra_gateway_launch_forms(command, args):
    spec = parse_server("gateway", {"command": command, "args": args})
    assert is_mcptidy_entry("gateway", spec) is True


def test_detects_command_list_gateway_form():
    spec = parse_server("gateway", {"command": ["uvx", PINNED, "serve", "--profile", "default"]})
    assert is_mcptidy_entry("gateway", spec) is True


def test_unrelated_uvx_server_is_not_the_gateway():
    spec = parse_server("other", {"command": "uvx", "args": ["some-small-server", "serve"]})
    assert is_mcptidy_entry("other", spec) is False


@pytest.mark.asyncio
async def test_wrap_pins_running_version_and_unwraps(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {"noisy": _stdio_server(python_cmd, 20, "noisy")}
    _write_config(config, original)
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == PINNED
    loaded = load_config(config)
    assert is_mcptidy_entry("mcptidy", loaded.servers["mcptidy"]) is True
    unwrap_config(config_path=str(config), client=None, profile="default")
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]
    assert restored["mcpServers"]["noisy"]["args"] == original["noisy"]["args"]


@pytest.mark.asyncio
async def test_wrap_no_pin_and_custom_pin(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 20, "noisy")})
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="open",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
        pin=False,
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == "mcptidy"
    unwrap_config(config_path=str(config), client=None, profile="open")

    await wrap_config(
        config_path=str(config),
        client=None,
        profile="custom",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
        pin_version="9.9.9",
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == "mcptidy==9.9.9"


def test_cli_wrap_pin_flags(tmp_path, mcptidy_home, python_cmd, monkeypatch, capsys):
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 4, "noisy")})
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 4}),
    )
    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--no-pin", "--profile", "legacy"])
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == "mcptidy"
    assert main(["unwrap", "--config", str(config), "--profile", "legacy"]) == 0

    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--pin", "0.4.0", "--profile", "old"])
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == "mcptidy==0.4.0"
    assert main(["unwrap", "--config", str(config), "--profile", "old"]) == 0

    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--pin", "0.4.0", "--no-pin"])
    captured = capsys.readouterr()
    assert code == 1
    assert "either --pin VERSION or --no-pin" in captured.err


@pytest.mark.asyncio
async def test_rewrap_recognizes_legacy_unpinned_and_pinned_entries(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {
        "noisy": _stdio_server(python_cmd, 20, "noisy"),
        "tiny": _stdio_server(python_cmd, 2, "tiny"),
    }
    _write_config(config, original)
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20, "tiny": 2},
        pin=False,
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    wrapped["mcpServers"]["mcptidy"]["args"][0] = "mcptidy"
    wrapped["mcpServers"]["later"] = _stdio_server(python_cmd, 20, "later")
    _write_config(config, wrapped["mcpServers"])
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
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["mcpServers"]["mcptidy"]["args"][0] == PINNED
    assert "later" not in data["mcpServers"]

    data["mcpServers"]["evenlater"] = _stdio_server(python_cmd, 20, "evenlater")
    _write_config(config, data["mcpServers"])
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"tiny": 2, "evenlater": 20},
    )
    assert result["rewrapped"] is True
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["mcpServers"]["mcptidy"]["args"][0] == PINNED
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    assert "later" in profile["wrapped_servers"]
    assert "evenlater" in profile["wrapped_servers"]


@pytest.mark.asyncio
async def test_wrap_skips_gateway_entry_with_nondefault_name(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "gateway": {"command": "uvx", "args": [PINNED, "serve", "--profile", "default"]},
            "later": _stdio_server(python_cmd, 20, "later"),
        },
    )
    with pytest.raises(RuntimeError, match="Run unwrap first"):
        await wrap_config(
            config_path=str(config),
            client=None,
            profile="default",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=True,
            tool_counts={"later": 20, "gateway": 2},
        )


@pytest.mark.asyncio
async def test_unwrap_legacy_unpinned_gateway(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {"noisy": _stdio_server(python_cmd, 20, "noisy")}
    _write_config(config, original)
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="legacy",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
        pin=False,
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"][0] == "mcptidy"
    unwrap_config(config_path=str(config), client=None, profile="legacy")
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]
    assert restored["mcpServers"]["noisy"]["args"] == original["noisy"]["args"]

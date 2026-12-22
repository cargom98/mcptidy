from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mcptidy.cli import main
from mcptidy.paths import profile_path
from mcptidy.wrap import unwrap_config, wrap_config


def _write_config(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


@pytest.mark.asyncio
async def test_wrap_dry_run_does_not_touch_disk(tmp_path, mcptidy_home, python_cmd, capsys):
    config = tmp_path / "mcp.json"
    original = {
        "noisy": _stdio_server(python_cmd, 20, "noisy"),
        "tiny": _stdio_server(python_cmd, 2, "tiny"),
    }
    _write_config(config, original)
    before = config.read_text(encoding="utf-8")
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=True,
        tool_counts={"noisy": 22, "tiny": 4},
    )
    assert result["dry_run"] is True
    assert "mcptidy" in result["mcp_json"]["mcpServers"]
    assert "noisy" not in result["mcp_json"]["mcpServers"]
    assert "tiny" in result["mcp_json"]["mcpServers"]
    assert config.read_text(encoding="utf-8") == before
    assert not profile_path("default").exists()
    leftovers = [p for p in mcptidy_home.rglob("*") if p.is_file()]
    assert leftovers == []


@pytest.mark.asyncio
async def test_wrap_and_unwrap_roundtrip(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original_obj = {
        "mcpServers": {
            "noisy": _stdio_server(python_cmd, 20, "noisy"),
            "tiny": _stdio_server(python_cmd, 2, "tiny"),
        },
        "other": True,
    }
    original_text = json.dumps(original_obj, indent=2) + "\n"
    config.write_text(original_text, encoding="utf-8")
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=15,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 22, "tiny": 4},
    )
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["other"] is True
    assert "tiny" in wrapped["mcpServers"]
    assert "noisy" not in wrapped["mcpServers"]
    assert wrapped["mcpServers"]["mcptidy"] == {
        "command": "uvx",
        "args": ["mcptidy", "serve", "--profile", "default", "--mode", "hybrid", "--require-search", "--monitor"],
    }
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    assert "noisy" in profile["wrapped_servers"]
    assert profile["require_search"] is True
    assert profile["monitor"] is True
    if os.name != "nt":
        assert (profile_path("default").stat().st_mode & 0o777) == 0o600
    unwrap_config(config_path=str(config), client=None, profile="default")
    restored = config.read_text(encoding="utf-8")
    assert json.loads(restored) == original_obj
    assert "mcptidy" not in json.loads(restored)["mcpServers"]
    assert result["backup_path"]


@pytest.mark.asyncio
async def test_min_tools_and_only_exclude(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    _write_config(
        config,
        {
            "alpha": _stdio_server(python_cmd, 20, "alpha"),
            "beta": _stdio_server(python_cmd, 20, "beta"),
            "gamma": _stdio_server(python_cmd, 3, "gamma"),
        },
    )
    await wrap_config(
        config_path=str(config),
        client=None,
        profile="sel",
        min_tools=15,
        only={"beta"},
        exclude=set(),
        dry_run=False,
        tool_counts={"alpha": 22, "beta": 22, "gamma": 5},
    )
    data = json.loads(config.read_text(encoding="utf-8"))
    assert "beta" not in data["mcpServers"]
    assert "alpha" in data["mcpServers"]
    assert "gamma" in data["mcpServers"]
    unwrap_config(config_path=str(config), client=None, profile="sel")

    await wrap_config(
        config_path=str(config),
        client=None,
        profile="ex",
        min_tools=1,
        only=set(),
        exclude={"alpha"},
        dry_run=False,
        tool_counts={"alpha": 22, "beta": 22, "gamma": 5},
    )
    data = json.loads(config.read_text(encoding="utf-8"))
    assert "alpha" in data["mcpServers"]
    assert "beta" not in data["mcpServers"]
    assert "gamma" not in data["mcpServers"]


def test_cli_wrap_dry_run(tmp_path, mcptidy_home, python_cmd, capsys, monkeypatch):
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 18, "noisy")})
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 20}),
    )
    code = main(["wrap", "--config", str(config), "--dry-run"])
    captured = capsys.readouterr()
    assert code == 0
    assert "mcptidy" in captured.out
    assert json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["noisy"]


async def _async_counts(counts):
    return counts


def test_cli_wrap_defaults_write_search_and_monitor(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 4, "noisy")})
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 4}),
    )
    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--profile", "defaults"])
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"] == [
        "mcptidy",
        "serve",
        "--profile",
        "defaults",
        "--mode",
        "hybrid",
        "--require-search",
        "--monitor",
    ]
    profile = json.loads(profile_path("defaults").read_text(encoding="utf-8"))
    assert profile["require_search"] is True
    assert profile["monitor"] is True


def test_cli_wrap_require_search_persists_and_unwraps(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    original = {"noisy": _stdio_server(python_cmd, 4, "noisy"), "tiny": _stdio_server(python_cmd, 1, "tiny")}
    _write_config(config, original)
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 4, "tiny": 1}),
    )
    code = main(
        ["wrap", "--config", str(config), "--min-tools", "1", "--require-search", "--profile", "strict"]
    )
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"] == [
        "mcptidy",
        "serve",
        "--profile",
        "strict",
        "--mode",
        "hybrid",
        "--require-search",
        "--monitor",
    ]
    assert "noisy" not in wrapped["mcpServers"]
    assert "tiny" not in wrapped["mcpServers"]
    profile = json.loads(profile_path("strict").read_text(encoding="utf-8"))
    assert profile["require_search"] is True
    unwrap_code = main(["unwrap", "--config", str(config), "--profile", "strict"])
    assert unwrap_code == 0
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]
    assert restored["mcpServers"]["noisy"]["args"] == original["noisy"]["args"]
    assert restored["mcpServers"]["tiny"]["args"] == original["tiny"]["args"]
    assert "--require-search" not in json.dumps(restored)


def test_cli_wrap_opt_out_flags_persist_and_unwrap(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    original = {"noisy": _stdio_server(python_cmd, 4, "noisy")}
    _write_config(config, original)
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 4}),
    )
    code = main(
        [
            "wrap",
            "--config",
            str(config),
            "--min-tools",
            "1",
            "--no-require-search",
            "--no-monitor",
            "--profile",
            "open",
        ]
    )
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"] == [
        "mcptidy",
        "serve",
        "--profile",
        "open",
        "--mode",
        "hybrid",
        "--no-require-search",
        "--no-monitor",
    ]
    profile = json.loads(profile_path("open").read_text(encoding="utf-8"))
    assert profile["require_search"] is False
    assert profile["monitor"] is False
    unwrap_code = main(["unwrap", "--config", str(config), "--profile", "open"])
    assert unwrap_code == 0
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert "mcptidy" not in restored["mcpServers"]
    assert restored["mcpServers"]["noisy"]["args"] == original["noisy"]["args"]


def test_cli_wrap_bm25_opt_out_writes_mode(tmp_path, mcptidy_home, python_cmd, monkeypatch):
    config = tmp_path / "mcp.json"
    _write_config(config, {"noisy": _stdio_server(python_cmd, 4, "noisy")})
    monkeypatch.setattr(
        "mcptidy.wrap.count_tools_for_wrap",
        lambda config: _async_counts({"noisy": 4}),
    )
    code = main(["wrap", "--config", str(config), "--min-tools", "1", "--mode", "bm25", "--profile", "lexical"])
    assert code == 0
    wrapped = json.loads(config.read_text(encoding="utf-8"))
    assert wrapped["mcpServers"]["mcptidy"]["args"] == [
        "mcptidy",
        "serve",
        "--profile",
        "lexical",
        "--mode",
        "bm25",
        "--require-search",
        "--monitor",
    ]
    profile = json.loads(profile_path("lexical").read_text(encoding="utf-8"))
    assert profile["mode"] == "bm25"

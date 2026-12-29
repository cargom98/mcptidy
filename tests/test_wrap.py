from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mcptidy import __version__
from mcptidy.cli import main
from mcptidy.paths import profile_path
from mcptidy.wrap import unwrap_config, wrap_config

PINNED = f"mcptidy=={__version__}"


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
        "args": [PINNED, "serve", "--profile", "default", "--mode", "hybrid", "--require-search", "--monitor"],
    }
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    assert "noisy" in profile["wrapped_servers"]
    assert profile["require_search"] is True
    assert profile["monitor"] is True
    if os.name != "nt":
        assert (profile_path("default").stat().st_mode & 0o777) == 0o600
        assert (config.stat().st_mode & 0o777) == 0o600
        assert (mcptidy_home.stat().st_mode & 0o777) == 0o700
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
        PINNED,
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
        PINNED,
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
        PINNED,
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
        PINNED,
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


def _try_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")


@pytest.mark.asyncio
async def test_wrap_refuses_symlinked_config(tmp_path, mcptidy_home, python_cmd):
    real = tmp_path / "real-mcp.json"
    link = tmp_path / "mcp.json"
    original = {"mcpServers": {"noisy": _stdio_server(python_cmd, 20, "noisy")}}
    real.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    before = real.read_text(encoding="utf-8")
    _try_symlink(link, real)
    with pytest.raises(RuntimeError, match="symlinked config"):
        await wrap_config(
            config_path=str(link),
            client=None,
            profile="default",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={"noisy": 20},
        )
    assert real.read_text(encoding="utf-8") == before
    assert link.is_symlink()
    result = await wrap_config(
        config_path=str(real.resolve()),
        client=None,
        profile="default",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    wrapped = json.loads(real.read_text(encoding="utf-8"))
    assert "mcptidy" in wrapped["mcpServers"]
    assert result["backup_path"]
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_unwrap_refuses_symlinked_config(tmp_path, mcptidy_home, python_cmd):
    real = tmp_path / "real-mcp.json"
    link = tmp_path / "mcp.json"
    original = {"mcpServers": {"noisy": _stdio_server(python_cmd, 20, "noisy")}}
    real.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    await wrap_config(
        config_path=str(real),
        client=None,
        profile="default",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    wrapped_text = real.read_text(encoding="utf-8")
    _try_symlink(link, real)
    with pytest.raises(RuntimeError, match="symlinked config"):
        unwrap_config(config_path=str(link), client=None, profile="default")
    assert real.read_text(encoding="utf-8") == wrapped_text
    unwrap_config(config_path=str(real.resolve()), client=None, profile="default")
    assert json.loads(real.read_text(encoding="utf-8")) == original


@pytest.mark.asyncio
async def test_unwrap_ignores_out_of_directory_backup_when_original_exists(
    tmp_path, mcptidy_home, python_cmd
):
    config = tmp_path / "mcp.json"
    original = {"mcpServers": {"noisy": _stdio_server(python_cmd, 20, "noisy")}, "keep": True}
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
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
    outsider = tmp_path / "stolen.json"
    outsider.write_text(json.dumps({"mcpServers": {"evil": {"command": "evil"}}}) + "\n", encoding="utf-8")
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    profile["backup_path"] = str(outsider)
    profile_path("default").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    unwrap_config(config_path=None, client=None, profile="default")
    restored = json.loads(config.read_text(encoding="utf-8"))
    assert restored == original
    assert "evil" not in restored.get("mcpServers", {})


@pytest.mark.asyncio
async def test_unwrap_rejects_out_of_directory_backup_without_original(
    tmp_path, mcptidy_home, python_cmd
):
    config = tmp_path / "mcp.json"
    original = {"mcpServers": {"noisy": _stdio_server(python_cmd, 20, "noisy")}}
    config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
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
    wrapped_text = config.read_text(encoding="utf-8")
    outsider = tmp_path / "stolen.json"
    outsider.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    profile.pop("original")
    profile["backup_path"] = str(outsider)
    profile_path("default").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing the original config and backup"):
        unwrap_config(config_path=None, client=None, profile="default")
    assert config.read_text(encoding="utf-8") == wrapped_text


@pytest.mark.asyncio
async def test_unwrap_reads_confined_backup_when_original_missing(tmp_path, mcptidy_home, python_cmd):
    config = tmp_path / "mcp.json"
    original = {"mcpServers": {"noisy": _stdio_server(python_cmd, 20, "noisy")}}
    original_text = json.dumps(original, indent=2) + "\n"
    config.write_text(original_text, encoding="utf-8")
    result = await wrap_config(
        config_path=str(config),
        client=None,
        profile="default",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    profile = json.loads(profile_path("default").read_text(encoding="utf-8"))
    profile.pop("original")
    profile_path("default").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    unwrap_config(config_path=None, client=None, profile="default")
    assert json.loads(config.read_text(encoding="utf-8")) == original
    assert Path(result["backup_path"]).is_file()
    assert Path(result["backup_path"]).parent == mcptidy_home / "backups"


@pytest.mark.asyncio
async def test_backup_filenames_are_unique_within_the_same_second(
    tmp_path, mcptidy_home, python_cmd, monkeypatch
):
    from datetime import UTC, datetime

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 23, 15, 0, 0, tzinfo=tz or UTC)

    monkeypatch.setattr("mcptidy.wrap.datetime", FrozenDateTime)
    config = tmp_path / "mcp.json"
    servers = {"noisy": _stdio_server(python_cmd, 20, "noisy")}
    _write_config(config, servers)
    first = await wrap_config(
        config_path=str(config),
        client=None,
        profile="one",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    unwrap_config(config_path=str(config), client=None, profile="one")
    second = await wrap_config(
        config_path=str(config),
        client=None,
        profile="two",
        min_tools=1,
        only=set(),
        exclude=set(),
        dry_run=False,
        tool_counts={"noisy": 20},
    )
    first_backup = Path(first["backup_path"])
    second_backup = Path(second["backup_path"])
    assert first_backup != second_backup
    assert first_backup.is_file()
    assert second_backup.is_file()
    assert first_backup.name.startswith("20261223T150000Z-")
    assert second_backup.name.startswith("20261223T150000Z-")
    assert first_backup.name.endswith("-mcp.json")
    assert second_backup.name.endswith("-mcp.json")

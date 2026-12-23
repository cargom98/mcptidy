from __future__ import annotations

import os
from pathlib import Path

import pytest

from mcptidy.paths import (
    atomic_write_file,
    client_config_candidates,
    detect_config_path,
    ensure_private_dir,
    write_config_file,
    write_private_file,
)


def _assert_user_only(path: Path) -> None:
    if os.name != "nt":
        expected = 0o700 if path.is_dir() else 0o600
        assert (path.stat().st_mode & 0o777) == expected
        return
    import subprocess

    output = subprocess.check_output(["icacls", str(path)], text=True, stderr=subprocess.STDOUT)
    lowered = output.lower()
    for marker in (
        "everyone",
        "builtin\\users",
        "authenticated users",
        "nt authority\\system",
        "builtin\\administrators",
        "s-1-1-0",
        "s-1-5-11",
        "s-1-5-32-545",
        "s-1-5-18",
        "s-1-5-32-544",
    ):
        assert marker not in lowered, output


def test_windows_and_posix_candidates_are_absolute():
    pairs = client_config_candidates()
    assert pairs
    for _client, path in pairs:
        assert path.is_absolute()


def test_unknown_client_raises():
    try:
        client_config_candidates("nope")
    except ValueError as exc:
        assert "Unknown client" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_detect_missing_config(tmp_path, monkeypatch):
    monkeypatch.setattr("mcptidy.paths.home_dir", lambda: tmp_path)
    monkeypatch.setattr("mcptidy.paths.appdata_dir", lambda: tmp_path / "appdata")
    monkeypatch.chdir(tmp_path)
    try:
        detect_config_path()
    except FileNotFoundError as exc:
        assert "No MCP config found" in str(exc)
    else:
        raise AssertionError("expected FileNotFoundError")


def test_ensure_private_dir_tightens_mcptidy_home(mcptidy_home):
    if os.name != "nt":
        mcptidy_home.chmod(0o755)
        (mcptidy_home / "profiles").mkdir()
        (mcptidy_home / "profiles").chmod(0o755)
    ensure_private_dir(mcptidy_home / "profiles")
    _assert_user_only(mcptidy_home)
    _assert_user_only(mcptidy_home / "profiles")


def test_write_private_file_is_atomic_and_private(tmp_path, monkeypatch):
    dest = tmp_path / "secret.json"
    dest.write_text("old\n", encoding="utf-8")
    if os.name != "nt":
        dest.chmod(0o644)
    seen: dict[str, Path] = {}
    real_replace = os.replace

    def spy(src, dst):
        src_path = Path(src)
        dst_path = Path(dst)
        seen["src"] = src_path
        seen["dst"] = dst_path
        assert src_path.parent == dst_path.parent
        assert src_path.read_text(encoding="utf-8") == "new\n"
        assert dst_path.read_text(encoding="utf-8") == "old\n"
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    write_private_file(dest, "new\n")
    assert dest.read_text(encoding="utf-8") == "new\n"
    assert seen["dst"] == dest
    leftovers = [path for path in tmp_path.iterdir() if path.name.endswith(".tmp")]
    assert leftovers == []
    _assert_user_only(dest)


def test_write_config_file_sets_private_mode(tmp_path):
    dest = tmp_path / "mcp.json"
    dest.write_text("{}\n", encoding="utf-8")
    if os.name != "nt":
        dest.chmod(0o644)
    write_config_file(dest, '{"ok": true}\n')
    assert dest.read_text(encoding="utf-8") == '{"ok": true}\n'
    _assert_user_only(dest)


def test_atomic_write_refuses_symlink(tmp_path):
    real = tmp_path / "real.json"
    link = tmp_path / "link.json"
    real.write_text("keep\n", encoding="utf-8")
    try:
        link.symlink_to(real)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    with pytest.raises(RuntimeError, match="symlinked"):
        atomic_write_file(link, "changed\n")
    with pytest.raises(RuntimeError, match="symlinked"):
        write_config_file(link, "changed\n")
    assert real.read_text(encoding="utf-8") == "keep\n"
    assert link.is_symlink()

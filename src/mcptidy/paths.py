"""Cross-platform filesystem locations for mcptidy and common MCP clients."""

from __future__ import annotations

import os
import sys
from pathlib import Path

CLIENTS = ("cursor", "vscode", "claude", "kiro", "windsurf")


def home_dir() -> Path:
    return Path.home()


def mcptidy_home() -> Path:
    override = os.environ.get("MCPTIDY_HOME")
    if override:
        return Path(override).expanduser()
    return home_dir() / ".mcptidy"


def profiles_dir() -> Path:
    return mcptidy_home() / "profiles"


def backups_dir() -> Path:
    return mcptidy_home() / "backups"


def usage_dir() -> Path:
    return mcptidy_home() / "usage"


def usage_live_dir() -> Path:
    return usage_dir() / "live"


def profile_path(name: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name) or "default"
    return profiles_dir() / f"{safe}.json"


def appdata_dir() -> Path:
    if sys.platform == "win32":
        raw = os.environ.get("APPDATA")
        if raw:
            return Path(raw)
        return home_dir() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return home_dir() / "Library" / "Application Support"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg)
    return home_dir() / ".config"


def client_config_candidates(client: str | None = None) -> list[tuple[str, Path]]:
    """Return (client, path) pairs in detection order."""

    home = home_dir()
    appdata = appdata_dir()
    cwd = Path.cwd()
    catalog: dict[str, list[Path]] = {
        "cursor": [
            cwd / ".cursor" / "mcp.json",
            home / ".cursor" / "mcp.json",
        ],
        "vscode": [
            cwd / ".vscode" / "mcp.json",
            appdata / "Code" / "User" / "mcp.json",
            appdata / "Code - Insiders" / "User" / "mcp.json",
        ],
        "claude": [
            cwd / ".mcp.json",
            home / ".claude.json",
            appdata / "Claude" / "claude_desktop_config.json",
        ],
        "kiro": [
            cwd / ".kiro" / "settings" / "mcp.json",
            home / ".kiro" / "settings" / "mcp.json",
        ],
        "windsurf": [
            home / ".codeium" / "windsurf" / "mcp_config.json",
            appdata / "Windsurf" / "User" / "mcp.json",
        ],
    }
    if client:
        key = client.lower()
        if key not in catalog:
            raise ValueError(f"Unknown client {client!r}. Choose one of: {', '.join(CLIENTS)}")
        return [(key, path) for path in catalog[key]]
    ordered: list[tuple[str, Path]] = []
    for name in CLIENTS:
        ordered.extend((name, path) for path in catalog[name])
    return ordered


def detect_config_path(client: str | None = None) -> tuple[str | None, Path]:
    """Find the first existing MCP config. Raise FileNotFoundError if none exist."""

    candidates = client_config_candidates(client)
    for name, path in candidates:
        if path.is_file():
            return name, path
    searched = "\n".join(f"  {name}: {path}" for name, path in candidates)
    raise FileNotFoundError(
        "No MCP config found. Pass --config PATH or create one of:\n" + searched
    )


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)


def write_private_file(path: Path, text: str) -> None:
    ensure_private_dir(path.parent)
    path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)


def append_private_line(path: Path, line: str) -> None:
    ensure_private_dir(path.parent)
    payload = line if line.endswith("\n") else line + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(payload)
    if os.name != "nt":
        os.chmod(path, 0o600)

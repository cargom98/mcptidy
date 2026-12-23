"""Cross-platform filesystem locations for mcptidy and common MCP clients."""

from __future__ import annotations

import os
import sys
import tempfile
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


def refuse_symlink(path: Path, *, what: str = "path") -> None:
    """Raise if ``path`` is a symlink. Callers must pass the resolved path to proceed."""

    if path.is_symlink():
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        raise RuntimeError(
            f"Refusing to follow symlinked {what} {path}. Pass the resolved path {resolved} instead."
        )


def path_is_under(path: Path, directory: Path) -> bool:
    """Return True if ``path`` resolves to ``directory`` or a descendant of it."""

    try:
        path.resolve().relative_to(directory.resolve())
    except (ValueError, OSError):
        return False
    return True


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _restrict_private_dir(path)
    home = mcptidy_home()
    if path_is_under(path, home) and not _same_path(path, home):
        home.mkdir(parents=True, exist_ok=True)
        _restrict_private_dir(home)


def write_private_file(path: Path, text: str) -> None:
    ensure_private_dir(path.parent)
    atomic_write_file(path, text, private=True)


def write_config_file(path: Path, text: str) -> None:
    """Atomically rewrite an MCP config with user-only permissions. Do not follow symlinks."""

    refuse_symlink(path, what="config")
    atomic_write_file(path, text, private=True)


def append_private_line(path: Path, line: str) -> None:
    refuse_symlink(path, what="file")
    ensure_private_dir(path.parent)
    payload = line if line.endswith("\n") else line + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        handle = os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    _restrict_private_file(path)


def atomic_write_file(path: Path, text: str, *, private: bool = True) -> None:
    """Write ``text`` via a same-directory temp file, fsync, then ``os.replace``."""

    refuse_symlink(path, what="file")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            _restrict_private_file(tmp_path)
        os.replace(tmp_path, path)
        if private:
            _restrict_private_file(path)
        _fsync_dir(parent)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _restrict_private_dir(path: Path) -> None:
    if os.name == "nt":
        _restrict_windows_acl(path, directory=True)
        return
    os.chmod(path, 0o700)


def _restrict_private_file(path: Path) -> None:
    if os.name == "nt":
        _restrict_windows_acl(path, directory=False)
        return
    os.chmod(path, 0o600)


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _restrict_windows_acl(path: Path, *, directory: bool) -> None:
    """Replace the DACL with a protected user-only ACE. Fail closed on error."""

    import ctypes
    from ctypes import wintypes

    sid = _windows_current_user_sid()
    sddl = f"D:P(A;OICI;FA;;;{sid})" if directory else f"D:P(A;;FA;;;{sid})"

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    convert.restype = wintypes.BOOL

    get_dacl = advapi32.GetSecurityDescriptorDacl
    get_dacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    get_dacl.restype = wintypes.BOOL

    set_named = advapi32.SetNamedSecurityInfoW
    set_named.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    set_named.restype = wintypes.DWORD

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    descriptor = ctypes.c_void_p()
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise OSError(ctypes.get_last_error(), f"Could not build a user-only ACL for {path}")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not get_dacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise OSError(ctypes.get_last_error(), f"Could not read the user-only ACL for {path}")
        if not present:
            raise OSError(f"User-only ACL for {path} is missing a DACL")
        # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=0x4, PROTECTED_DACL_SECURITY_INFORMATION=0x80000000
        status = set_named(str(path), 1, 0x80000004, None, None, dacl, None)
        if status != 0:
            raise OSError(status, f"Could not apply a user-only ACL to {path}")
    finally:
        if descriptor:
            kernel32.LocalFree(descriptor)


def _windows_current_user_sid() -> str:
    import ctypes
    from ctypes import wintypes

    token_query = 0x0008
    token_user = 1

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("User", SidAndAttributes)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    open_token = advapi32.OpenProcessToken
    open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    open_token.restype = wintypes.BOOL

    get_info = advapi32.GetTokenInformation
    get_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_info.restype = wintypes.BOOL

    convert_sid = advapi32.ConvertSidToStringSidW
    convert_sid.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    convert_sid.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not open_token(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "Could not open the current process token")
    try:
        needed = wintypes.DWORD(0)
        get_info(token, token_user, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise OSError(ctypes.get_last_error(), "Could not size the current user token")
        buffer = ctypes.create_string_buffer(needed.value)
        if not get_info(token, token_user, buffer, needed.value, ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "Could not read the current user SID")
        user = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents
        sid_str = wintypes.LPWSTR()
        if not convert_sid(user.User.Sid, ctypes.byref(sid_str)):
            raise OSError(ctypes.get_last_error(), "Could not stringify the current user SID")
        try:
            if not sid_str.value:
                raise OSError("Current user SID is empty")
            return sid_str.value
        finally:
            kernel32.LocalFree(sid_str)
    finally:
        kernel32.CloseHandle(token)

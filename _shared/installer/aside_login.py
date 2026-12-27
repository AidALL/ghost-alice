"""Render the user login item for one installed Aside profile."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import ctypes
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import plistlib
import sys

import binding_validation

# Windows Known Folder GUID for FOLDERID_Startup: {B97D20BB-F46A-4C97-BA10-5E3608430854}
_FOLDERID_STARTUP_BYTES = (
    b"\xbb\x20\x7d\xb9\x6a\xf4\x97\x4c\xba\x10\x5e\x36\x08\x43\x08\x54"
)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _win32_known_folder_startup() -> Path | None:
    """Query Win32 SHGetKnownFolderPath(FOLDERID_Startup) when running on Windows."""
    if sys.platform != "win32":
        return None
    try:
        # Keep the GUID pointer signature local to this query. The account profile
        # lookup uses its own ctypes structure in the same process.
        shell32 = ctypes.WinDLL("shell32")
        ole32 = ctypes.WinDLL("ole32")
    except (AttributeError, OSError):
        return None
    guid = _GUID.from_buffer_copy(_FOLDERID_STARTUP_BYTES)
    path_ptr = ctypes.c_wchar_p()
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
    if hr != 0 or not path_ptr.value:
        return None
    try:
        return Path(path_ptr.value)
    finally:
        ole32.CoTaskMemFree(path_ptr)


def _same_home_as_account(home: PurePath) -> bool:
    """USERPROFILE can point at a test home while Startup still belongs to the signed-in user."""
    from installer import locations

    if not isinstance(home, Path):
        return False
    account = locations._windows_profile_known_folder()
    try:
        return bool(account) and home.samefile(account)
    except (OSError, ValueError):
        return False


def _validate_path(path: PurePath, *, require_name: bool = False) -> None:
    if not path.is_absolute() or ".." in path.parts or not str(path).isprintable():
        raise ValueError("Aside login requires absolute paths without traversal or control characters")
    if require_name and not path.name:
        raise ValueError("Aside login requires file paths")


def _coerce_path(value: str | PurePath, template: PurePath) -> PurePath:
    if isinstance(value, PurePath):
        return value
    if type(template) is PureWindowsPath:
        return PureWindowsPath(value)
    if type(template) is PurePosixPath:
        return PurePosixPath(value)
    return Path(value)


def expected_filename(profile: str, *, platform: str | None = None) -> str:
    """Return the platform's canonical login item filename for one validated profile."""
    profile_id = binding_validation.parse_profile_id(profile)
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return f"org.ghost-alice.aside.{profile_id}.plist"
    if plat == "win32":
        return f"Ghost-ALICE Aside {profile_id}.cmd"
    if plat == "linux":
        return f"ghost-alice-aside-{profile_id}.desktop"
    raise ValueError(f"Unsupported Aside login platform: {plat}")


def launcher(script: PurePath, profile: str) -> PurePath:
    profile_id = binding_validation.parse_profile_id(profile)
    return script.with_name(f"Ghost-ALICE Aside {profile_id}")


def command(
    python: PurePath,
    profile: str,
    script: PurePath,
    lifetime: PurePath,
    token: str,
    *,
    platform: str | None = None,
) -> list[PurePath | str]:
    """Use the same executable and `-I -B -X utf8` arguments at installation and sign-in."""
    profile_id = binding_validation.parse_profile_id(profile)
    plat = sys.platform if platform is None else platform
    program = launcher(script, profile_id) if plat == "darwin" else python
    return [
        program,
        "-I",
        "-B",
        "-X",
        "utf8",
        script,
        "--profile",
        profile_id,
        "--watch-profile",
        "--lifetime-file",
        lifetime,
        "--lifetime-id",
        token,
    ]


def resolve_login_root(
    home: PurePath,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> tuple[str, PurePath]:
    """Resolve the OS-approved login directory root identifier and path (FS-2)."""
    _validate_path(home)
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return "launch_agents", home / "Library/LaunchAgents"
    if plat == "linux":
        source_env = os.environ if env is None else env
        raw_xdg = str(source_env.get("XDG_CONFIG_HOME") or "").strip()
        if raw_xdg:
            xdg_path = _coerce_path(raw_xdg, home)
            if xdg_path.is_absolute():
                _validate_path(xdg_path)
                return "xdg_config", xdg_path / "autostart"
        return "home", home / ".config/autostart"
    if plat == "win32":
        fallback = home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
        resolved: str | PurePath | None = None
        if known_folder_fn is not None:
            resolved = known_folder_fn()
        elif sys.platform == "win32" and _same_home_as_account(home):
            resolved = _win32_known_folder_startup()
        if resolved is not None and str(resolved).strip():
            startup_path = _coerce_path(resolved, home)
            _validate_path(startup_path)
            return "windows_startup", startup_path
        return "windows_startup", fallback
    raise ValueError(f"Unsupported Aside login platform: {plat}")


def entry_with_root(
    home: PurePath,
    profile: str,
    script: PurePath,
    lifetime: PurePath,
    token: str,
    *,
    platform: str | None = None,
    python_executable: str | PurePath | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> tuple[str, PurePath, bytes]:
    """Pin the interpreter and installed watcher, returning `(root_id, target_path, content)`."""
    try:
        profile_id = binding_validation.parse_profile_id(profile)
    except ValueError as exc:
        raise ValueError("Aside login requires a decimal profile number") from exc
    if not binding_validation.is_valid_token(token):
        raise ValueError("Invalid Aside lifetime ID")

    plat = sys.platform if platform is None else platform
    if plat not in ("win32", "darwin", "linux"):
        raise ValueError(f"Unsupported Aside login platform: {plat}")

    raw_python = sys.executable if python_executable is None else python_executable
    python = _coerce_path(raw_python, home)
    for path in (home, python, script, lifetime):
        _validate_path(path)
    for path in (python, script, lifetime):
        _validate_path(path, require_name=True)

    root_id, login_dir = resolve_login_root(
        home, platform=plat, env=env, known_folder_fn=known_folder_fn
    )
    _validate_path(login_dir)

    argv = command(python, profile_id, script, lifetime, token, platform=plat)
    filename = expected_filename(profile_id, platform=plat)
    target = login_dir / filename
    return root_id, target, render_entry(profile_id, argv, platform=plat)


def render_entry(profile_id: str, argv: list[PurePath | str], *, platform: str) -> bytes:
    """Serialize the command so the same format can verify an existing registration."""
    name = f"Ghost-ALICE Aside {profile_id}"
    if platform == "darwin":
        label = f"org.ghost-alice.aside.{profile_id}"
        return plistlib.dumps(
            {"Label": label, "ProgramArguments": list(map(str, argv)), "RunAtLoad": True}
        )

    # cmd.exe expands variables inside quotes. Desktop Exec also has field codes
    # and two escaping layers. Refuse ambiguous paths before rendering either.
    windows = platform == "win32"
    python = argv[0]
    reserved = '"%!<>|?*' if windows else '"%$`\\'
    if any(char in str(path) for path in argv if isinstance(path, PurePath) for char in reserved):
        raise ValueError("Unsafe character in Aside login command path")
    line = " ".join(f'"{arg}"' if isinstance(arg, PurePath) else arg for arg in argv)
    if windows:
        # WIN-6 (Human User Decision #2): preserve visible console window on Windows Startup.
        data = f"@chcp 65001 >nul || exit /b 1\r\n@title {name}\r\n@{line}\r\n"
        return data.encode("utf-8")

    if "=" in str(python):
        raise ValueError("Freedesktop Exec cannot use an interpreter path containing '='")
    data = f"[Desktop Entry]\nType=Application\nName={name}\nExec={line}\n"
    return data.encode("utf-8")


def entry(
    home: Path,
    profile: str,
    script: Path,
    lifetime: Path,
    token: str,
    *,
    platform: str | None = None,
    python_executable: str | PurePath | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> tuple[Path, bytes]:
    """Pin the interpreter and installed watcher, without resolving a versioned symlink."""
    _, target, data = entry_with_root(
        home,
        profile,
        script,
        lifetime,
        token,
        platform=platform,
        python_executable=python_executable,
        env=env,
        known_folder_fn=known_folder_fn,
    )
    return target, data  # type: ignore[return-value]

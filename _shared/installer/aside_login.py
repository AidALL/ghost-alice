"""Render the user login item for one installed Aside profile."""
from __future__ import annotations

from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import plistlib
import re
import sys


def launcher(script: PurePath, profile: str) -> PurePath:
    return script.with_name(f"Ghost-ALICE Aside {profile}")


def command(python: PurePath, profile: str, script: PurePath, lifetime: PurePath, token: str):
    """Use the same executable and arguments at installation and sign-in."""
    program = launcher(script, profile) if sys.platform == "darwin" else python
    return [program, "-I", "-B", script, "--profile", profile,
            "--watch-profile", "--lifetime-file", lifetime, "--lifetime-id", token]


def entry(home: Path, profile: str, script: Path, lifetime: Path, token: str) -> tuple[Path, bytes]:
    """Pin the interpreter and installed watcher, without resolving a versioned symlink."""
    if not isinstance(profile, str) or not re.fullmatch(r"0|[1-9][0-9]*", profile):
        raise ValueError("Aside login requires a decimal profile number")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", token):
        raise ValueError("Invalid Aside lifetime ID")
    if sys.platform not in ("win32", "darwin", "linux"):
        raise ValueError(f"Unsupported Aside login platform: {sys.platform}")

    windows = sys.platform == "win32"
    python = (PureWindowsPath if windows else PurePosixPath)(sys.executable)
    for path in (home, python, script, lifetime):
        if not path.is_absolute() or ".." in path.parts or not str(path).isprintable():
            raise ValueError("Aside login requires absolute paths without traversal or control characters")
    if not all(path.name for path in (python, script, lifetime)):
        raise ValueError("Aside login requires file paths")

    name = f"Ghost-ALICE Aside {profile}"
    argv = command(python, profile, script, lifetime, token)
    if sys.platform == "darwin":
        label = f"org.ghost-alice.aside.{profile}"
        target = home / "Library/LaunchAgents" / f"{label}.plist"
        return target, plistlib.dumps({"Label": label, "ProgramArguments": list(map(str, argv)), "RunAtLoad": True})

    # cmd.exe expands variables inside quotes. Desktop Exec also has field codes
    # and two escaping layers. Refuse ambiguous paths before rendering either.
    reserved = '"%!<>|?*' if windows else '"%$`\\'
    if any(char in str(path) for path in (python, script, lifetime) for char in reserved):
        raise ValueError("Unsafe character in Aside login command path")
    line = " ".join(f'"{arg}"' if isinstance(arg, PurePath) else arg for arg in argv)
    if windows:
        startup = home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
        data = f"@chcp 65001 >nul || exit /b 1\r\n@title {name}\r\n@{line}\r\n"
        return startup / f"{name}.cmd", data.encode("utf-8")

    if "=" in str(python):
        raise ValueError("Freedesktop Exec cannot use an interpreter path containing '='")
    target = home / ".config/autostart" / f"ghost-alice-aside-{profile}.desktop"
    data = f"[Desktop Entry]\nType=Application\nName={name}\nExec={line}\n"
    return target, data.encode("utf-8")

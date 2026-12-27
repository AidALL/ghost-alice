"""OS single-effect boundary for user adapters (D-4 permissions, D-5d login items, D-7 macOS launchers, FS-2)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
import os
from pathlib import Path, PurePath
import stat
import subprocess
import sys

import macos_launcher
import install_destination
import runtime_resolver
from installer import adapter_inventory, aside_login
from installer.adapter_model import BASE, READER
from installer_assets import path_entry_kind


def hold_write_parent(path: Path, stack: ExitStack, pinned: set[Path], *, create: bool) -> None:
    """Keep Windows directory entries in place through publication and rollback."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Invalid adapter path: {path}")
    install_destination.assert_mutation_path(path)
    if path.parent in pinned:
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_dir = kernel.CreateFileW
    open_dir.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_dir.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    # FILE_LIST_DIRECTORY, share read/write but never delete, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    for directory in reversed(path.parents):
        if directory in pinned or directory == directory.parent:
            continue
        if path_entry_kind(directory) == "absent":
            if not create:
                return
            directory.mkdir(exist_ok=True)
        handle = open_dir(str(directory), 1, 3, None, 3, 0x02200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(close, handle)
        kind = path_entry_kind(directory)
        if kind != "directory":
            raise ValueError(f"Unexpected {kind} at {directory}")
        pinned.add(directory)


def resolve_adapter_python(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the verified Python launch path for user adapters, honoring explicit overrides and stable links."""
    source_env = os.environ if env is None else env
    raw_explicit = explicit if explicit is not None and str(explicit).strip() else source_env.get("GHOST_ALICE_PYTHON")
    if raw_explicit is not None and str(raw_explicit).strip():
        binding = runtime_resolver.resolve_python_runtime(
            consumer="aside",
            explicit_path=raw_explicit,
            env=source_env,
        )
        if binding.registered_status != "valid" or not binding.launch_path:
            raise ValueError(f"Configured adapter Python is unavailable: {binding.detail or binding.registered_status}")
        return binding.launch_path
    return str(runtime_resolver.stable_launch_path(Path(sys.executable)))


def resolve_python_binding(
    *,
    consumer: str = "aside",
    explicit_path: str | Path | None = None,
    registered_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> runtime_resolver.PythonRuntimeBinding:
    """Expose the full PythonRuntimeBinding from the unified runtime resolver."""
    return runtime_resolver.resolve_python_runtime(
        consumer=consumer,
        explicit_path=explicit_path,
        registered_path=registered_path,
        env=env,
    )


def file_mode(path: Path) -> int | None:
    """Return POSIX permission bits for `path` or None if absent (D-4)."""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None


def resolve_login_root(
    home: Path,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> tuple[str, Path]:
    """Resolve the OS-approved login item root directory (FS-2)."""
    root_id, login_dir = aside_login.resolve_login_root(
        home, platform=platform, env=env, known_folder_fn=known_folder_fn
    )
    return root_id, Path(login_dir)


def render_login_entry(
    home: Path,
    profile: str,
    script: Path,
    lifetime: Path,
    token: str,
    *,
    platform: str | None = None,
    python_executable: str | None = None,
    env: Mapping[str, str] | None = None,
    known_folder_fn: Callable[[], str | PurePath | None] | None = None,
) -> tuple[str, Path, bytes]:
    """Render one OS login item via aside_login (D-5d, WIN-6, FS-2)."""
    root_id, target, data = aside_login.entry_with_root(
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
    return root_id, Path(target), data


def render_macos_launcher(interpreter: str) -> bytes:
    """Render the 2-line named macOS launchd executable (D-7)."""
    return macos_launcher.python_launcher(interpreter)


def check_profile(home: Path, profile: str, *, python_executable: str | None = None) -> None:
    """Verify the installed Aside reader and profile SQLite schema using `-I -B -X utf8`."""
    exe = python_executable or resolve_adapter_python()
    try:
        result = subprocess.run(
            [exe, "-I", "-B", "-X", "utf8", str(home / READER), "--profile", profile, "--check-profile"],
            cwd=home,
            env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Aside profile {profile} did not respond") from exc
    if result.returncode:
        raise ValueError(
            f"Aside profile {profile} is unavailable or incompatible. Check state.db and the reader version."
        )


def start_watcher(
    home: Path,
    profile: str,
    token: str,
    *,
    python_executable: str | None = None,
    platform: str | None = None,
) -> int:
    """Start the installed Aside watcher now as well as at next login."""
    exe = python_executable or resolve_adapter_python()
    argv = aside_login.command(
        Path(exe),
        profile,
        home / READER,
        home / BASE / f"aside-{profile}.enabled",
        token,
        platform=platform,
    )
    return launch_reader(home, profile, list(map(str, argv)))


def launch_reader(home: Path, profile: str, command: list[str]) -> int:
    """Run the selected registration in the profile owner's home, including during rollback."""
    # The reader must not inherit a lock or a session from an installer or a calling agent.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GHOST_ALICE_")}
    env.update(HOME=str(home), USERPROFILE=str(home))
    options = dict(creationflags=subprocess.CREATE_NEW_CONSOLE) if os.name == "nt" else dict(start_new_session=True)
    process = subprocess.Popen(
        command,
        cwd=home,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )
    try:
        code = process.wait(timeout=0.4)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise ValueError(f"Aside reader for profile {profile} stopped at launch (exit {code})")
    print(f"Aside reader for profile {profile} started (PID {process.pid})")
    return process.pid


class DefaultAdapterEffects:
    """Concrete AdapterEffects backed by the local operating system."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        known_folder_fn: Callable[[], str | PurePath | None] | None = None,
    ):
        self._env = env
        self._known_folder_fn = known_folder_fn

    def read_local(self, path: Path, root: Path) -> bytes | None:
        return adapter_inventory.read_local(path, root)

    def read_external_local(self, path: Path, root: Path) -> bytes | None:
        return adapter_inventory.read_external_local(path, root)

    def path_kind(self, path: Path) -> str:
        return path_entry_kind(path)

    def file_mode(self, path: Path) -> int | None:
        return file_mode(path)

    def resolve_login_root(self, home: Path, *, platform: str | None = None) -> tuple[str, Path]:
        return resolve_login_root(
            home, platform=platform, env=self._env, known_folder_fn=self._known_folder_fn
        )

    def render_login_entry(
        self,
        home: Path,
        profile: str,
        script: Path,
        lifetime: Path,
        token: str,
        *,
        platform: str | None = None,
        python_executable: str | None = None,
    ) -> tuple[str, Path, bytes]:
        return render_login_entry(
            home,
            profile,
            script,
            lifetime,
            token,
            platform=platform,
            python_executable=python_executable,
            env=self._env,
            known_folder_fn=self._known_folder_fn,
        )

    def render_macos_launcher(self, interpreter: str) -> bytes:
        return render_macos_launcher(interpreter)

    def check_profile(self, home: Path, profile: str, *, python_executable: str | None = None) -> None:
        check_profile(home, profile, python_executable=python_executable)

    def start_watcher(
        self,
        home: Path,
        profile: str,
        token: str,
        *,
        python_executable: str | None = None,
    ) -> int:
        return start_watcher(home, profile, token, python_executable=python_executable)

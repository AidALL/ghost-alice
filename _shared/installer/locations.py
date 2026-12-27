"""Host locations the installer reads and writes.

Separates the 6 host responsibility sets (`ARCH-7`, `EQ-01`) while preserving
`PLATFORMS = ("claude", "codex")` for native-hook compatibility.
`install_hooks.py` keeps its own copy of the home rules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path, PureWindowsPath
import shlex
import subprocess
import sys

import binding_validation
import hook_definitions
from hook_definitions import (
    ALL_HOSTS,
    NATIVE_HOOK_PLATFORMS,
    SUPPORTED_PLATFORMS as PLATFORMS,
)
from installer_assets import path_entry_kind

# The 6 separated responsibility sets (ARCH-7, EQ-01):
# - ALL_HOSTS: install targets / equal first-class hosts
# - NATIVE_HOOK_PLATFORMS (PLATFORMS alias): hosts with native hooks.json / settings.json
# - PROJECT_ADAPTER_PLATFORMS: hosts with global user adapters & explicit project adapters
# - PROCESS_OBSERVATION_HOSTS: hosts observed for running processes & shutdown scope
# - LEDGER_BINDING_PROVIDERS: hosts observed for ledger bindings & 9-step record_move
# - MANAGED_SERVICE_PARTICIPANTS: managed background service participants
PROJECT_ADAPTER_PLATFORMS = ("antigravity", "aside")
PROCESS_OBSERVATION_HOSTS = ALL_HOSTS
LEDGER_BINDING_PROVIDERS = ALL_HOSTS
MANAGED_SERVICE_PARTICIPANTS = ("gateway", "aside")

# Package entry point for each installed management command.
MANAGEMENT_COMMANDS = {
    'ghost-alice': 'install.sh',
    'ghost-alice.ps1': 'install.ps1',
    'ghost-alice.cmd': 'install.cmd',
}


def command_line(*words: object) -> str:
    """The command that users type on this operating system."""
    return subprocess.list2cmdline(map(str, words)) if os.name == 'nt' else shlex.join(map(str, words))


def management_source_root(root: Path) -> Path:
    """Reach the installer even when legacy Windows MAX_PATH hides its entry scripts."""
    if (not isinstance(root, PureWindowsPath) or not root.is_absolute()
            or root.drive.startswith(("\\\\?\\", "\\\\.\\"))
            or len(str(root / "_shared/installer/cli.py").encode("utf-16-le")) < 2 * 260):
        return root
    if root.drive.startswith("\\\\"):
        return type(root)("\\\\?\\UNC\\" + str(root)[2:])
    return type(root)("\\\\?\\" + str(root))


def management_command(*arguments: str) -> str:
    """The installed command, with `arguments`, that users invoke for installation and updates."""
    directory = record_root() / 'bin'
    if os.name == 'nt':
        return _powershell_command(directory / 'ghost-alice.ps1', *arguments)
    return command_line(directory / 'ghost-alice', *arguments)


def package_script(package: Path) -> Path:
    """The installer script executed by the supported shell on this platform."""
    return package / ('install.ps1' if os.name == 'nt' else 'install.sh')


def package_command(package: Path, *arguments: str) -> str:
    """The command that starts the installer of `package` with `arguments`."""
    script = package_script(package)
    if os.name == 'nt':
        return _powershell_command(script, *arguments)
    return command_line('bash', script, *arguments)


def _powershell_command(script: Path, *arguments: str) -> str:
    return command_line('pwsh', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script, *arguments)


def _is_msys_posix_path(value: str) -> bool:
    """Detect Git Bash / MSYS POSIX-style HOME values such as `/c/Users/name`."""
    return value.startswith("/") and not value.startswith("//")


def _windows_profile_known_folder() -> str | None:
    """Query Win32 FOLDERID_Profile via SHGetKnownFolderPath on Windows."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Profile = {5E6C858F-0E22-4760-9AFE-EA3317B67173}
        folder_id = _GUID(
            0x5E6C858F,
            0x0E22,
            0x4760,
            (ctypes.c_ubyte * 8)(0x9A, 0xFE, 0xEA, 0x33, 0x17, 0xB6, 0x71, 0x73),
        )
        ptr = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(ptr))
        if hr == 0 and ptr.value:
            try:
                return ptr.value
            finally:
                ole32.CoTaskMemFree(ptr)
    except (AttributeError, OSError, ValueError):
        return None
    return None


def home(
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
    known_folder_fn: Callable[[], str | Path | None] | None = None,
) -> Path:
    """Resolve the account home directory.

    On POSIX, prefer `$HOME` else `Path.home()`.
    On Windows (`os.name == 'nt'`), prioritize `USERPROFILE` / Known Folder before
    Git Bash `HOME` unless explicitly consistent (`WIN-1`).
    """
    env_map = os.environ if env is None else env
    target_os = os.name if os_name is None else os_name
    home_env = (env_map.get("HOME") or "").strip()
    if target_os == "nt":
        userprofile = (env_map.get("USERPROFILE") or "").strip()
        if userprofile:
            return Path(userprofile)
        known = known_folder_fn() if known_folder_fn is not None else _windows_profile_known_folder()
        if known:
            return Path(known)
        if home_env and not _is_msys_posix_path(home_env):
            return Path(home_env)
        return Path.home()
    return Path(home_env) if home_env else Path.home()


def _resolve_base_home(explicit: Path | None) -> Path:
    return home() if explicit is None else Path(explicit)


def claude_home() -> Path:
    """`$CLAUDE_CONFIG_DIR` or `~/.claude`."""
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(value) if value else home() / ".claude"


def codex_home() -> Path:
    """`$CODEX_HOME` or `~/.codex`."""
    value = os.environ.get("CODEX_HOME")
    return Path(value) if value else home() / ".codex"


def antigravity_config_dir(home: Path | None = None) -> Path:
    """`<home>/.gemini/config`."""
    return _resolve_base_home(home) / ".gemini" / "config"


def antigravity_plugin_dir(home: Path | None = None) -> Path:
    """`<home>/.gemini/config/plugins/ghost-alice`."""
    return antigravity_config_dir(home) / "plugins" / "ghost-alice"


def aside_root(home: Path | None = None) -> Path:
    """`<home>/.aside`."""
    return _resolve_base_home(home) / ".aside"


def shared_skills_dir() -> Path:
    """`~/.agents/skills`: the Codex skill root."""
    return home() / ".agents" / "skills"


def skills_dir(platform: str) -> Path:
    """Return the host skill installation root for any supported host in ALL_HOSTS."""
    if platform == "claude":
        return claude_home() / "skills"
    if platform == "codex":
        return shared_skills_dir()
    if platform == "antigravity":
        return antigravity_config_dir() / "skills"
    if platform == "aside":
        return record_root() / "adapters" / "skills"
    raise ValueError(f"unknown platform: {platform}")


def runtime_shared_dir() -> Path:
    """`$GHOST_ALICE_RUNTIME_SHARED_DIR` or `~/.ghost-alice/runtime/current/_shared`."""
    value = os.environ.get("GHOST_ALICE_RUNTIME_SHARED_DIR")
    return Path(value) if value else home() / ".ghost-alice" / "runtime" / "current" / "_shared"


def runtime_root() -> Path:
    """The folder of the runtime shared dir (`~/.ghost-alice/runtime/current`): the runtime `_shared` and the
    companion scripts the context gateway runs from are published under it."""
    return runtime_shared_dir().parent


def ghost_root() -> Path:
    """`$GHOST_ALICE_GHOST_ROOT` or `~/.ghost-alice`."""
    value = os.environ.get("GHOST_ALICE_GHOST_ROOT")
    return Path(value) if value else home() / ".ghost-alice"


def install_state_dir() -> Path:
    """`~/.ghost-alice/install-state`: the hosts' install-state manifests and the records next to them."""
    return home() / ".ghost-alice" / "install-state"


def install_state_path(platform: str) -> Path:
    """`~/.ghost-alice/install-state/<platform>.json`."""
    return install_state_dir() / f"{platform}.json"


def install_state_manifests(directory: Path) -> list[Path]:
    """Inventory candidates for this and other host adapters, excluding installer sidecars."""
    sidecars = {'source-repo-hook-path.json', 'codex-hook-feature-change.json', 'codex-project-trust-change.json'}
    sidecars.update(f'{host}-registry-health.json' for host in ALL_HOSTS)
    found = []
    for path in sorted(Path(directory).glob('*.json')):
        if path.name in sidecars:
            continue
        if path.stem not in ALL_HOSTS and path.is_file() and not path.is_symlink():
            # Keep inventories from another adapter, and unresolved files that may still represent a host.
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                pass
            else:
                if not isinstance(data, dict) or ('targets' not in data and data.get('platform') != path.stem):
                    continue
        found.append(path)
    return found


def events_log(platform: str) -> Path:
    """`~/.ghost-alice/install-state/<platform>-events.jsonl`."""
    return home() / ".ghost-alice" / "install-state" / f"{platform}-events.jsonl"


def pending_root(platform: str) -> Path:
    """`~/.ghost-alice/pending-merges/<platform>`."""
    return home() / ".ghost-alice" / "pending-merges" / platform


def addons_dir(platform: str) -> Path:
    """`~/.ghost-alice/addons/<platform>`."""
    return home() / ".ghost-alice" / "addons" / platform


def resources_dir(platform: str) -> Path:
    """`~/.ghost-alice/resources/<platform>`."""
    return home() / ".ghost-alice" / "resources" / platform


def claude_commands_dir() -> Path:
    """`<claude_home>/commands`."""
    return claude_home() / "commands"


def install_log_root(base: Path | None = None) -> Path:
    """`~/.ghost-alice/install`, under `base` instead of the home when one is given."""
    return (Path(base) if base is not None else home()) / ".ghost-alice" / "install"


def record_root() -> Path:
    """`~/.ghost-alice` under HOME: the folder of the install lock, the install record
    (current detail and legacy incompatibility notice) and the publish rollbacks (`rollbacks/<txid>/`). It does not
    follow `GHOST_ALICE_GHOST_ROOT`, so the record stays next to the lock its writers hold."""
    return home() / ".ghost-alice"


def git_hooks_dir() -> Path:
    """`~/.ghost-alice/git-hooks`: the folder the registered repository's `core.hooksPath` names."""
    return record_root() / "git-hooks"


def install_lock_path() -> Path:
    """`~/.ghost-alice/install.lock`."""
    return record_root() / "install.lock"


def ledger_root() -> Path:
    """The fixed record location owned by the installation beside its lock."""
    return record_root().resolve() / 'session-intent'


def addon_source_cache_root() -> Path:
    """`$GHOST_ALICE_ADDON_SOURCE_CACHE_DIR` or `~/.ghost-alice/addon-source-cache`."""
    value = os.environ.get("GHOST_ALICE_ADDON_SOURCE_CACHE_DIR")
    return Path(value) if value else home() / ".ghost-alice" / "addon-source-cache"


def deprecated_skill_backup_root() -> Path:
    """`~/.ghost-alice/deprecated-skill-backups`."""
    return home() / ".ghost-alice" / "deprecated-skill-backups"


def prefers_copy_install(platform: str) -> bool:
    """Codex installs copies so external changes can be protected; the installer does not record their writer. Claude links."""
    return platform == "codex"


def detect_present_platforms() -> list[str]:
    """Native-hook platforms present: `claude` when its home exists, then `codex`."""
    found = []
    if claude_home().is_dir():
        found.append("claude")
    if codex_home().is_dir():
        found.append("codex")
    return found


def _is_real_dir(root: Path, *parts: str) -> bool:
    current = root
    for part in parts:
        current = current / part
        if path_entry_kind(current) != "directory":
            return False
    return True


def detect_all_present_hosts(home: Path | None = None) -> list[str]:
    """Return present hosts among all 4 equal hosts in canonical ALL_HOSTS order."""
    found: set[str] = set()
    if home is None:
        found.update(detect_present_platforms())
        base = _resolve_base_home(None)
    else:
        base = Path(home)
        if (base / ".claude").is_dir():
            found.add("claude")
        if (base / ".codex").is_dir():
            found.add("codex")
    if any(_is_real_dir(base, ".gemini", name) for name in ("antigravity", "antigravity-ide", "antigravity-cli")):
        found.add("antigravity")
    if _is_real_dir(base, ".aside", "u"):
        try:
            entries = sorted((base / ".aside" / "u").iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if binding_validation.is_valid_profile_id(entry.name) and path_entry_kind(entry) == "directory":
                found.add("aside")
                break
    return [host for host in ALL_HOSTS if host in found]


def detect_uninstall_platforms() -> list[str]:
    """Present native-hook homes, then native platforms with an install-state file, each once, in that order."""
    found = detect_present_platforms()
    for platform in PLATFORMS:
        if platform not in found and install_state_path(platform).is_file():
            found.append(platform)
    return found

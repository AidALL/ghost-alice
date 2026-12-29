"""What the installer registers in the host: hooks, managed rule blocks, command wrappers,
and 2-stage 4-host process observation with zero regular expressions (`RX-03`, `W-REQ-7`, `MAC-LIVE-1`, `ARCH-7`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
import configparser
from dataclasses import dataclass, field
import json
import ntpath
import os
from pathlib import Path
import plistlib
import posixpath
import shlex
import shutil
import signal
import sys
from typing import TYPE_CHECKING, Any
from xml.parsers.expat import ExpatError

import binding_validation
import hook_definitions
import ledger_access
from installer import addons, locations, report, runner, source, terminal

if TYPE_CHECKING:
    from installer.cli import Context

CODEX_BOOTSTRAP_MARKER = "# Ghost-ALICE Codex Bootstrap"
CODEX_MANAGED_BLOCK_BEGIN = "<!-- Ghost-ALICE managed block begin: codex-bootstrap -->"
CODEX_MANAGED_BLOCK_END = "<!-- Ghost-ALICE managed block end: codex-bootstrap -->"
CLAUDE_BOOTSTRAP_MARKER = "# Ghost-ALICE Claude Bootstrap"
CLAUDE_MANAGED_BLOCK_BEGIN = "<!-- Ghost-ALICE managed block begin: claude-bootstrap -->"
CLAUDE_MANAGED_BLOCK_END = "<!-- Ghost-ALICE managed block end: claude-bootstrap -->"
HOOK_ACTION_LABEL = " + ".join(hook_definitions.CORE_HOOK_IDS)
GLOBAL_RULE_BLOCKS = "_shared/global_rule_blocks.py"

# All 4 equal hosts mapped cleanly with zero None values (EQ-05, MAC-LIVE-1).
MACOS_DESKTOP_BUNDLES = {
    'com.openai.codex': 'codex',
    'com.openai.codex.cli': 'codex',
    'com.openai.sky.app': 'codex',
    'com.openai.sky.CUAService': 'codex',
    'com.anthropic.claudefordesktop': 'claude',
    'com.google.antigravity': 'antigravity',
    'at.studio.AsideBrowser': 'aside',
}
# Distinct bundles that share an executable basename with a CLI (e.g. `claude`)
# and must NEVER be classified as a host CLI or desktop app (MAC-LIVE-1).
MACOS_EXCLUDED_BUNDLES = frozenset({
    'com.anthropic.claude-code-url-handler',
})

# Executable stem -> product names declared by the executable or desktop entry.
DESKTOP_PRODUCTS = {
    'chatgpt': ('chatgpt', 'chatgpt desktop', 'codex'),
    'claude': ('claude', 'claude desktop'),
    'aside': ('aside', 'aside browser', 'asidebrowser'),
    'antigravity': ('antigravity', 'google antigravity'),
}
DESKTOP_PRODUCT_HOST = {
    'chatgpt': 'codex',
    'claude': 'claude',
    'aside': 'aside',
    'antigravity': 'antigravity',
}
WINDOWS_INSPECTED_EXECUTABLES = (
    'ChatGPT.exe',
    'Claude.exe',
    'Aside.exe',
    'Antigravity.exe',
    'aside-daemon.exe',
    'aside-memory-engine.exe',
    'codex-computer-use.exe',
)
_CODEX_CUA_PRODUCTS = frozenset({'codex', 'chatgpt', 'chatgpt desktop', 'codex computer use'})
_LEDGER_CLI_SCRIPTS = frozenset({
    ledger_access.LEDGER_PATH.name,
    'session_intent_analyzer_hook.py',
    'session_check_cache.py',
    'claude_stop_verification_hook.py',
    'pending_merge_precheck_hook.py',
    'io_trace_hook.py',
    'response_route.py',
    'context_lifecycle.py',
    'completion_assessment.py',
    'source_lookup.py',
})
_MANAGED_ANTIGRAVITY_SCRIPT_SUFFIXES = (
    '/.ghost-alice/adapters/bin/intent.py',
    '/.agents/ghost-alice/intent.py',
    '/platforms/antigravity/intent.py',
)
_MANAGED_ASIDE_SCRIPT_SUFFIXES = (
    '/.ghost-alice/adapters/bin/aside_sync.py',
    '/.agents/ghost-alice/aside_sync.py',
    '/platforms/aside/sync.py',
)


@dataclass(frozen=True)
class DesktopApp:
    """One desktop process and the window state covered by the user's consent."""

    identity: str
    started: int
    windowless: bool = False  # Confirmed zero main-window handle on Windows.


@dataclass(frozen=True)
class WindowsProcessCandidate:
    """Stage 1 Windows process classification (identity only; grants no shutdown authority, W-REQ-7)."""

    pid: int
    host: str | None
    role: str  # 'desktop' | 'cli' | 'daemon' | 'helper' | 'unknown' | 'unrelated'
    executable: str
    product_name: str
    packaged: bool = False
    detail: str = ''


@dataclass(frozen=True)
class WindowsProcessActionDecision:
    """Stage 2 Windows pre-action verification (PID+StartTime, SessionId, parent order, scope, W-REQ-7)."""

    pid: int
    host: str | None
    role: str
    action: str  # 'desktop_close' | 'desktop_wait' | 'force_backend' | 'manual' | 'skip' | 'unknown'
    started: int | None = None
    desktop_app: DesktopApp | None = None
    detail: str = ''


@dataclass(frozen=True)
class WriterObservation:
    """A process observation. The installer separately obtains consent for each action."""

    state: str
    detail: str = ''
    pids: tuple[int, ...] = ()
    programs: tuple[tuple[int, str], ...] = ()
    ancestor_pids: tuple[int, ...] = ()
    manual_pids: tuple[int, ...] = ()
    desktop_apps: dict[int, DesktopApp] = field(default_factory=dict)
    windows_force: dict[int, int] = field(default_factory=dict)  # PID -> exact creation FILETIME
    # Desktop supervisors in shutdown order, each with the PIDs it can restart.
    windows_owners: dict[int, tuple[int, ...]] = field(default_factory=dict)


def affected_shutdown_hosts(
    changed_hosts: Sequence[str] | Collection[str],
    active_journal_hosts: Sequence[str] | Collection[str] = (),
    ledger_move_hosts: Sequence[str] | Collection[str] = (),
) -> frozenset[str]:
    """Compute resource-based shutdown scope across all 4 equal hosts (ARCH-7)."""
    affected: set[str] = set()
    for group in (changed_hosts, active_journal_hosts, ledger_move_hosts):
        for item in group or ():
            if item == 'adapters':
                affected.update(locations.PROJECT_ADAPTER_PLATFORMS)
            elif item in locations.PROCESS_OBSERVATION_HOSTS:
                affected.add(item)
    return frozenset(affected)


def _is_script_runtime_name(name: str) -> bool:
    """Zero-regex check for python, pythonw, python3, python3.<digits>, or node (RX-03)."""
    if name in ('node', 'python', 'pythonw', 'python3'):
        return True
    if name.startswith('python3.'):
        minor = name[len('python3.'):]
        return bool(minor) and minor.isascii() and minor.isdigit()
    return False


def _split_windows_cmdline_tokens(command: str | None) -> list[str]:
    """Split a Windows command line into tokens without regex."""
    if not isinstance(command, str) or not command.strip():
        return []
    tokens = hook_definitions._split_windows_command(command)
    if tokens is not None:
        return tokens
    try:
        return [arg.strip('"') for arg in shlex.split(command, posix=False)]
    except ValueError:
        return [part.strip('"') for part in command.split()]


def _has_chromium_type_flag(command: str | None, *, argv: Sequence[str] | None = None) -> bool:
    """Zero-regex check for Electron/Chromium `--type=...` helper flag (RX-03)."""
    tokens = list(argv) if argv is not None else _split_windows_cmdline_tokens(command)
    return any(isinstance(token, str) and token.startswith('--type=') for token in tokens)


def _strip_python_options(args: list[str]) -> list[str]:
    """Advance past Python interpreter options to the script path without regex (RX-03)."""
    remaining = list(args)
    while remaining and remaining[0].startswith('-'):
        option = remaining[0]
        if option == '-':
            break
        if option == '--':
            remaining = remaining[1:]
            break
        if option == '--check-hash-based-pycs':
            remaining = remaining[2:]
            continue
        if option.startswith('--'):
            remaining = remaining[1:]
            continue
        flags = option[1:]
        stop_short = False
        separate_value = False
        for idx, ch in enumerate(flags):
            if ch in ('c', 'm'):
                stop_short = True
                break
            if ch in ('W', 'X'):
                separate_value = idx == len(flags) - 1
                break
        if stop_short:
            break
        remaining = remaining[2:] if separate_value else remaining[1:]
    return remaining


def _matches_bundle_executable(path: Path, bundle_executable: str) -> bool:
    """Match a macOS bundle executable directly or via a symlink inside `Contents/MacOS` (MAC-LIVE-1)."""
    if path.name == bundle_executable:
        return True
    try:
        if not path.is_symlink():
            return False
        raw_target = os.readlink(path)
        target_path = Path(raw_target)
        if not target_path.is_absolute():
            target_path = path.parent / target_path
        normalized_target = Path(os.path.normpath(str(target_path)))
        normalized_macos = Path(os.path.normpath(str(path.parent)))
        if normalized_target.parent == normalized_macos and normalized_target.name == bundle_executable:
            return True
        resolved = path.resolve(strict=True)
        if resolved.parent == path.parent.resolve(strict=True) and resolved.name == bundle_executable:
            return True
    except OSError:
        return False
    return False


def _macos_bundle_classification(executable: str) -> tuple[str | None, bool]:
    """Return `(matched_bundle_id, is_bundle_executable)` for a macOS `.app/Contents/MacOS/...` path."""
    if '/Contents/MacOS/' not in executable:
        return None, False
    path = Path(executable)
    contents = path.parent.parent
    if not path.is_absolute() or path.parent.name != 'MacOS' or contents.name != 'Contents' or contents.parent.suffix != '.app':
        return None, False
    try:
        with (contents / 'Info.plist').open('rb') as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return None, False
    if not isinstance(info, dict):
        return None, False
    bundle_executable = info.get('CFBundleExecutable')
    identifier = info.get('CFBundleIdentifier')
    if not isinstance(bundle_executable, str) or not _matches_bundle_executable(path, bundle_executable):
        return None, False
    if isinstance(identifier, str) and identifier in MACOS_DESKTOP_BUNDLES:
        return identifier, True
    if isinstance(identifier, str) and identifier:
        return None, True
    return None, False


def _macos_desktop_bundle(executable: str) -> str | None:
    """Identify a tracked macOS bundle's main executable regardless of installed name, location, or symlink."""
    bundle_id, _ = _macos_bundle_classification(executable)
    return bundle_id


def _macos_launch_times(bundles: dict[int, str]) -> dict[int, int]:
    script = """ObjC.import('AppKit')
function run(args) {
    const result = {}
    for (let i = 0; i < args.length; i += 2) {
        const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(args[i]))
        if (!app.isNil() && ObjC.unwrap(app.bundleIdentifier) === args[i+1] && !app.launchDate.isNil())
            result[args[i]] = Math.round(app.launchDate.timeIntervalSince1970 * 1000)
    }
    return JSON.stringify(result)
}"""
    args = [arg for pid, bundle in bundles.items() for arg in (str(pid), bundle)]
    try:
        result = runner.run_command(['/usr/bin/osascript', '-l', 'JavaScript', '-e', script, *args], capture=True)
        times = json.loads(result.stdout or '') if result.ok else {}
        if isinstance(times, dict):
            return {int(pid): start for pid, start in times.items() if type(start) is int and start > 0}
    except (OSError, ValueError):
        pass
    return {}


def _linux_process(pid: int) -> DesktopApp:
    proc = Path('/proc') / str(pid)
    # Field 2 can contain spaces and parentheses. Field 22 counts clock ticks since boot.
    fields = (proc / 'stat').read_bytes().rsplit(b')', 1)[-1].split()
    return DesktopApp(os.readlink(proc / 'exe'), int(fields[19]))


def _linux_desktop_executables() -> set[Path]:
    """Read the XDG application registrations. Never execute a desktop entry."""
    home = os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local/share')
    system = os.environ.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share'
    executables = set()
    seen = set()
    for root in (home, *system.split(os.pathsep)):
        if not Path(root).is_absolute():
            continue
        directory = Path(root) / 'applications'
        for path in directory.rglob('*.desktop'):
            # Higher-priority entries, including Hidden=true, replace the same desktop file ID.
            entry_id = '-'.join(path.relative_to(directory).parts)
            if entry_id in seen or not path.is_file():
                continue
            seen.add(entry_id)
            try:
                config = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=False)
                config.read(path, encoding='utf-8')
                entry = config['Desktop Entry']
                if entry.get('Type') != 'Application' or entry.getboolean('Hidden', False):
                    continue
                argv = shlex.split(entry.get('Exec', ''))
                if not argv:
                    continue
                program = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
                if not program:
                    continue
                executable = Path(program).resolve(strict=True)
                if entry.get('Name', '').casefold() in DESKTOP_PRODUCTS.get(executable.name.casefold(), ()):
                    executables.add(executable)
            except (configparser.Error, KeyError, OSError, RuntimeError, ValueError):
                continue
    return executables


def _ancestor_pids(pid: int, parents: dict[int, int]) -> set[int]:
    result = set()
    while pid and pid not in result:
        result.add(pid)
        pid = parents.get(pid, 0)
    return result


def _is_under_windows_root(executable: str, root: str | None) -> bool:
    if not root or not ntpath.isabs(root) or not executable or not ntpath.isabs(executable):
        return False
    norm_root = ntpath.normcase(ntpath.normpath(root))
    norm_exe = ntpath.normcase(ntpath.normpath(executable))
    return norm_exe.startswith(norm_root + '\\')


def classify_windows_process_candidate(
    row: Mapping[str, Any],
    *,
    parent_executable: str = '',
    codex_root: str | None = None,
) -> WindowsProcessCandidate:
    """Stage 1 Windows process classification (W-REQ-7).

    Separates candidate identity (`ExecutablePath`, `ProductName`, Appx package root, parent)
    from action verification. Never grants shutdown authority on its own.
    """
    pid = int(row['ProcessId'])
    executable = str(row.get('ExecutablePath') or row.get('Name') or '')
    stem = ntpath.basename(executable).lower().removesuffix('.exe')
    product = str(row.get('ProductName') or '').strip().casefold()
    command = row.get('CommandLine')
    root = codex_root if codex_root is not None else row.get('CodexRoot')
    packaged = _is_under_windows_root(executable, root if isinstance(root, str) else None)
    same_exe_as_parent = bool(
        parent_executable
        and executable
        and ntpath.normcase(parent_executable) == ntpath.normcase(executable)
    )
    chromium_helper = same_exe_as_parent or _has_chromium_type_flag(command)

    if stem == 'chatgpt':
        if packaged or product in DESKTOP_PRODUCTS['chatgpt']:
            role = 'helper' if chromium_helper else 'desktop'
            return WindowsProcessCandidate(pid, 'codex', role, executable, product, packaged=packaged)
        return WindowsProcessCandidate(pid, None, 'unrelated', executable, product)

    if stem == 'codex-computer-use':
        in_codex_cua = '.codex\\computer-use\\' in ntpath.normcase(executable)
        if packaged or product in _CODEX_CUA_PRODUCTS or in_codex_cua:
            role = 'helper' if chromium_helper else 'desktop'
            return WindowsProcessCandidate(pid, 'codex', role, executable, product, packaged=packaged)
        return WindowsProcessCandidate(
            pid,
            'codex',
            'unknown',
            executable,
            product,
            detail='Unverified codex-computer-use.exe product metadata',
        )

    if stem == 'claude':
        if product in DESKTOP_PRODUCTS['claude']:
            role = 'helper' if chromium_helper else 'desktop'
            return WindowsProcessCandidate(pid, 'claude', role, executable, product)
        if product == 'claude code':
            return WindowsProcessCandidate(pid, 'claude', 'cli', executable, product)
        if product:
            return WindowsProcessCandidate(pid, None, 'unrelated', executable, product)
        return WindowsProcessCandidate(
            pid,
            'claude',
            'unknown',
            executable,
            product,
            detail='Cannot distinguish Claude desktop from Claude Code',
        )

    if stem == 'codex':
        return WindowsProcessCandidate(pid, 'codex', 'cli', executable, product, packaged=packaged)

    if stem == 'antigravity':
        if product in DESKTOP_PRODUCTS['antigravity']:
            role = 'helper' if chromium_helper else 'desktop'
            return WindowsProcessCandidate(pid, 'antigravity', role, executable, product)
        if product:
            return WindowsProcessCandidate(pid, None, 'unrelated', executable, product)
        return WindowsProcessCandidate(
            pid,
            'antigravity',
            'unknown',
            executable,
            product,
            detail='Unverified Antigravity.exe product metadata',
        )

    if stem == 'aside':
        if product in DESKTOP_PRODUCTS['aside']:
            role = 'helper' if chromium_helper else 'desktop'
            return WindowsProcessCandidate(pid, 'aside', role, executable, product)
        if product:
            return WindowsProcessCandidate(pid, None, 'unrelated', executable, product)
        return WindowsProcessCandidate(
            pid,
            'aside',
            'unknown',
            executable,
            product,
            detail='Unverified Aside.exe product metadata',
        )

    if stem == 'aside-daemon':
        in_aside_dir = 'aside' in ntpath.dirname(executable).lower()
        if product in DESKTOP_PRODUCTS['aside'] or in_aside_dir:
            return WindowsProcessCandidate(pid, 'aside', 'daemon', executable, product)
        return WindowsProcessCandidate(
            pid,
            'aside',
            'unknown',
            executable,
            product,
            detail='Unverified aside-daemon.exe metadata',
        )

    if stem == 'aside-memory-engine':
        if product in DESKTOP_PRODUCTS['aside']:
            return WindowsProcessCandidate(pid, 'aside', 'helper', executable, product)
        return WindowsProcessCandidate(
            pid,
            'aside',
            'unknown',
            executable,
            product,
            detail='Unverified aside-memory-engine.exe helper; not targeted for shutdown',
        )

    if stem == 'language_server':
        return WindowsProcessCandidate(
            pid,
            None,
            'unknown',
            executable,
            product,
            detail='Unverified language_server.exe helper; not targeted for shutdown',
        )

    for host in locations.NATIVE_HOOK_PLATFORMS:
        if stem.startswith((host + ' helper', host + ' (')):
            return WindowsProcessCandidate(pid, host, 'helper', executable, product)

    return WindowsProcessCandidate(pid, None, 'unrelated', executable, product)


def verify_windows_process_for_action(
    candidate: WindowsProcessCandidate,
    row: Mapping[str, Any],
    *,
    expected_session_id: int | None = None,
    parent_started: int | None = None,
    verified_argv: Sequence[str] | None = None,
    affected_hosts: Collection[str] | None = None,
) -> WindowsProcessActionDecision:
    """Stage 2 Windows pre-action verification (W-REQ-7).

    Verifies PID + StartTime, SessionId, parent start-order, verified argv, and
    resource intersection before allowing any shutdown action. Unverified helpers
    remain `unknown` and are never targeted for shutdown.
    """
    if candidate.role == 'unrelated':
        return WindowsProcessActionDecision(candidate.pid, None, 'unrelated', 'skip', detail=candidate.detail)
    if candidate.role == 'unknown':
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            'unknown',
            'unknown',
            detail=candidate.detail or 'Unverified process metadata',
        )
    if affected_hosts is not None and candidate.host not in affected_hosts:
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            candidate.role,
            'skip',
            detail='Host outside affected shutdown scope',
        )
    row_session = row.get('SessionId')
    if expected_session_id is not None and row_session is not None and row_session != expected_session_id:
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            candidate.role,
            'unknown',
            detail='Process belongs to a different Windows session',
        )
    raw_started = row.get('StartTime')
    started = raw_started if type(raw_started) is int and raw_started > 0 else None
    if parent_started is not None and started is not None and parent_started > started:
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            candidate.role,
            'manual',
            started=started,
            detail='Parent start time is newer than child (possible PID reuse)',
        )
    if verified_argv is not None and candidate.role == 'desktop' and _has_chromium_type_flag(None, argv=verified_argv):
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            'helper',
            'skip',
            started=started,
            detail='Chromium helper process',
        )

    handle = row.get('MainWindowHandle')
    lookup_error = row.get('WindowLookupError')
    if candidate.role == 'desktop':
        if not ntpath.isabs(candidate.executable) or not candidate.executable.lower().endswith('.exe'):
            return WindowsProcessActionDecision(
                candidate.pid,
                candidate.host,
                'desktop',
                'manual',
                detail='Process executable path unavailable',
            )
        if type(handle) is not int or lookup_error:
            return WindowsProcessActionDecision(
                candidate.pid,
                candidate.host,
                'desktop',
                'manual',
                detail='Main-window lookup unavailable: ' + str(lookup_error or 'no result'),
            )
        if started is None:
            return WindowsProcessActionDecision(
                candidate.pid,
                candidate.host,
                'desktop',
                'manual',
                detail='Process start time unavailable',
            )
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            'desktop',
            'desktop_wait' if handle == 0 else 'desktop_close',
            started=started,
            desktop_app=DesktopApp(candidate.executable, started, windowless=handle == 0),
        )

    if candidate.role == 'cli':
        if type(handle) is not int or lookup_error:
            return WindowsProcessActionDecision(
                candidate.pid,
                candidate.host,
                'cli',
                'manual',
                detail='Main-window lookup unavailable: ' + str(lookup_error or 'no result'),
            )
        if not ntpath.isabs(candidate.executable) or started is None:
            return WindowsProcessActionDecision(
                candidate.pid, candidate.host, 'cli', 'manual',
                detail='Process start time unavailable' if started is None else 'Process executable path unavailable',
            )
        if handle == 0:
            return WindowsProcessActionDecision(
                candidate.pid,
                candidate.host,
                'cli',
                'force_backend',
                started=started,
            )
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            'cli',
            'desktop_close',
            started=started,
            desktop_app=DesktopApp(candidate.executable, started),
        )

    if candidate.role == 'daemon':
        return WindowsProcessActionDecision(
            candidate.pid,
            candidate.host,
            'daemon',
            'manual',
            started=started,
            detail='Daemon lifecycle is owned by its host app or participant',
        )

    return WindowsProcessActionDecision(
        candidate.pid,
        candidate.host,
        'helper',
        'skip',
        started=started,
        detail='Helper process is not targeted directly',
    )


def _windows_codex_owners(pid: int, executables: dict[int, str], parents: dict[int, int],
                          packages: dict[int, str]) -> list[int]:
    """Follow only the desktop and utility processes that own this packaged Codex backend."""
    package = packages.get(pid)
    if not package or ntpath.basename(executables[pid]).lower() != 'codex.exe':
        return []
    parent = parents.get(pid)
    desktop = ntpath.normcase(executables.get(parent, ''))
    if ntpath.basename(desktop) != 'chatgpt.exe':
        return []
    owners = []
    while (parent and parent not in owners and packages.get(parent) == package
           and ntpath.normcase(executables.get(parent, '')) == desktop):
        owners.append(parent)
        parent = parents.get(parent)
    return owners


def _process_argv(pid: int, platform: str) -> list[str]:
    """Read actual argument boundaries; ps's displayed command loses spaces and quoting."""
    if platform == 'linux':
        raw = (Path('/proc') / str(pid) / 'cmdline').read_bytes()
        return [os.fsdecode(arg) for arg in raw.rstrip(b'\0').split(b'\0')] if raw else []
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # Darwin CTL_KERN, KERN_PROCARGS2.
    size = ctypes.c_size_t()
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), 'Process argument size is unavailable')
    buffer = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), 'Process arguments are unavailable')
    raw = buffer.raw[:size.value]
    count = int.from_bytes(raw[:4], sys.byteorder)
    arguments = raw[raw.index(b'\0', 4) + 1:].lstrip(b'\0').split(b'\0')[:count]
    if count < 1 or len(arguments) != count:
        raise ValueError('Process arguments are incomplete')
    return [os.fsdecode(arg) for arg in arguments]


def _windows_process_command(command: str, *, executable: str | None = None) -> runner.ToolResult:
    # The console code page and Python's default pipe encoding can differ on Windows.
    command = '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); ' + command
    env = {'GHOST_ALICE_DESKTOP_EXE': executable} if executable else None
    return runner.run_command(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                              capture=True, encoding='utf-8', env=env)


def _windows_process_rows(include_desktops: bool) -> list[dict]:
    """Inspect live Windows process metadata across sessions and the registered Codex package."""
    inspected_names = ','.join(f'"{name}"' for name in WINDOWS_INSPECTED_EXECUTABLES) if include_desktops else ''
    command = """
$session = (Get-Process -Id $PID).SessionId
$rows = @(Get-CimInstance Win32_Process -ErrorAction Stop)
$root = $null
if ($rows.Name -contains "ChatGPT.exe" -or $rows.Name -contains "codex-computer-use.exe") {
    try {
        $root = Get-AppxPackage -Name OpenAI.Codex -ErrorAction Stop |
            Where-Object {$_.PackageFamilyName -eq "OpenAI.Codex_2p2nqsd0c76g0"} |
            Select-Object -First 1 -ExpandProperty InstallLocation
    } catch { $root = $null }
}
$rows | ForEach-Object {
    $row = $_
    $handle = $started = $failure = $product = $null
    try {
        $proc = Get-Process -Id $row.ProcessId -ErrorAction Stop
        $handle = $proc.MainWindowHandle.ToInt64()
        if ($proc.SessionId -eq $session -and ($proc.ProcessName + ".exe") -eq $row.Name) {
            $started = $proc.StartTime.ToFileTimeUtc()
            if ($row.Name -in @(%s) -and $proc.Path -eq $row.ExecutablePath) {
                try { $product = $proc.MainModule.FileVersionInfo.ProductName } catch { $product = $null }
            }
        }
    } catch { $failure = $_.Exception.Message }
    [pscustomobject]@{
        ProcessId=$row.ProcessId; ParentProcessId=$row.ParentProcessId; SessionId=$row.SessionId
        CurrentSessionId=$session
        Name=$row.Name; ExecutablePath=$row.ExecutablePath; CommandLine=$row.CommandLine
        ProductName=$product; CodexRoot=$root; MainWindowHandle=$handle; StartTime=$started
        WindowLookupError=$failure
    }
} | ConvertTo-Json -Compress
""" % inspected_names
    result = _windows_process_command(command)
    if not result.ok:
        raise ValueError(result.stderr or 'Windows process discovery failed')
    rows = json.loads(result.stdout or '')
    return [rows] if isinstance(rows, dict) else rows


def _norm_slash_path(value: str | Path) -> str:
    text = str(value).replace('\\', '/')
    if not text:
        return ''
    return posixpath.normpath(text)


def _is_managed_adapter_script(script: str, host: str) -> bool:
    """Match the active checkout or the verified bytes of a registered installation or project."""
    from installer import adapter_inventory, adapter_model, adapter_transaction

    path = Path(script)
    if not path.is_absolute() or '..' in path.parts:
        return False
    try:
        source = runner.REPO_ROOT / 'platforms' / host / ('intent.py' if host == 'antigravity' else 'sync.py')
        if path == source and source.is_file() and not source.is_symlink():
            return True
        home = locations.record_root().parent
        relative = adapter_model.INTENT if host == 'antigravity' else adapter_model.READER
        if path == home / relative:
            raw = adapter_inventory.read_local(home / adapter_model.MANIFEST, home)
            registration = adapter_inventory.load_manifest(raw, home)
            if not any(item.split(':')[0] == host for item in registration['profiles']):
                return False
            root = home
        else:
            relative = adapter_model.PROJECT_INTENT if host == 'antigravity' else adapter_model.PROJECT_ASIDE_SYNC
            if len(path.parents) < 3 or path != path.parents[2] / relative:
                return False
            root = path.parents[2]
            raw = adapter_inventory.read_local(root / adapter_model.PROJECT_MANIFEST, root)
            registration = adapter_transaction.load_project_manifest(raw, {})
            if host not in registration['hosts']:
                return False
        content = adapter_inventory.read_local(path, root)
        return content is not None and adapter_transaction.digest(content) == registration['files'].get(relative)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return False


def _matches_python_executable(observed: str, registered: str) -> bool:
    """A macOS framework launcher execs Python.app from its own interpreter version."""
    actual, expected = Path(observed), Path(registered).resolve(strict=True)
    if actual.samefile(expected):
        return True
    if sys.platform != 'darwin' or expected.parent.name != 'bin':
        return False
    version = expected.parent.parent
    if version.parent.name != 'Versions' or version.parent.parent.name != 'Python.framework':
        return False
    return actual.samefile(version / 'Resources/Python.app/Contents/MacOS/Python')


def _references_aside_watcher(argv: Sequence[str], managed_watchers: Collection, *, windows: bool) -> bool:
    from installer import aside_participant

    return '--watch-profile' in argv and any(
        aside_participant._same_path_text(value, item.lifetime_file, windows=windows)
        for option, value in zip(argv, argv[1:]) if option == '--lifetime-file'
        for item in managed_watchers if isinstance(item, aside_participant.AsideWatcherParticipant)
    )


def _is_managed_aside_watcher(argv: Sequence[str], pid: int, managed_watchers: Collection, *, windows_row=None) -> bool:
    """Only a registered participant can account for a live reader before the stop phase."""
    from installer import aside_participant

    for item in managed_watchers:
        if not isinstance(item, aside_participant.AsideWatcherParticipant) or not item.python_executable:
            continue
        if not aside_participant._matches_watcher_tokens(
                argv, profile=item.profile, lifetime_file=item.lifetime_file, script=item.script,
                token=item.token, windows=windows_row is not None, previous=item.previous):
            continue
        try:
            if windows_row is not None:
                aside_participant._verify_windows_watcher(pid, windows_row, argv[0], item.python_executable)
            else:
                aside_participant._verify_interpreter(pid, argv[0], item.python_executable)
            if item.acknowledges_process(pid):
                return True
        except (OSError, ValueError, aside_participant.AsideServiceError):
            continue
    return False


def _attribute_script_host(argv: list[str], name: str, args: list[str]) -> tuple[str | None, str, bool]:
    """Identify the host and script basename for a live Python or Node process without regex (PX-14, B-03).

    Returns `(host, script_basename, is_ghost_alice_script)`.
    """
    if not args:
        return None, '', False
    script = args[0].replace('\\', '/')
    script_name = ntpath.basename(script)
    if name == 'node' and script_name in locations.NATIVE_HOOK_PLATFORMS:
        return script_name, script_name, True
    if script.endswith('/@openai/codex/bin/codex.js'):
        return 'codex', script_name, True
    if script.endswith('/@anthropic-ai/claude-code/cli.js'):
        return 'claude', script_name, True
    if script_name == 'hook_profile_gate.py':
        # Pass argv directly without shlex.join() round-trip (F-03, PX-14).
        parsed = hook_definitions.parse_hook_runner_argv(argv)
        if parsed is None:
            parsed = hook_definitions.parse_hook_runner_argv([argv[0], *args])
        return (parsed or {}).get('platform'), script_name, True
    if script_name == 'intent.py':
        if _is_managed_adapter_script(script, 'antigravity'):
            return 'antigravity', script_name, True
        return None, script_name, False
    if script_name in ('aside_sync.py', 'sync.py'):
        if _is_managed_adapter_script(script, 'aside'):
            return 'aside', script_name, True
        return None, script_name, False
    if script_name in _LEDGER_CLI_SCRIPTS:
        # A parent app does not establish the CLI's environment-bound or default record host.
        host = next((arg.split('=', 1)[1] for arg in args[1:] if arg.startswith('--platform=')), None)
        if '--platform' in args:
            index = args.index('--platform') + 1
            host = args[index] if index < len(args) else None
        return host, script_name, True
    return None, script_name, False


def observe_writers(
    platforms,
    *,
    platform: str | None = None,
    include_desktops: bool = False,
    desktop_hosts: Collection[str] | None = None,
    exclude_managed_watchers: bool = False,
    managed_watchers: Collection = (),
) -> dict[str, WriterObservation]:
    """Observe supported 4-host processes and surviving host ledger/hook CLIs.

    The OS inventory covers the current POSIX user or Windows processes. Missing CLI identity or
    unverified Windows host candidates remain `unknown`. This snapshot neither tracks process history
    nor proves that no writer can start after the observation. Only installation asks for a separate
    desktop group. Record movement and cleanup check the selected hosts alone.
    """
    selected = tuple(dict.fromkeys(platforms))
    if not selected:
        return {}
    platform = sys.platform if platform is None else platform
    manual = {}
    windows_force = {}
    windows_visible = set()
    windows_started = {}
    windows_owners = {}
    windows_products = {}
    windows_packages = {}
    windows_rows_by_pid: dict[int, dict[str, Any]] = {}
    expected_session_id: int | None = None
    inspect_products = False
    linux_desktops = None
    try:
        if platform == 'win32':
            processes = []
            native = {host + '.exe' for host in locations.NATIVE_HOOK_PLATFORMS}
            inspect_products = include_desktops or any(
                host not in locations.NATIVE_HOOK_PLATFORMS for host in selected
            )
            win_rows = _windows_process_rows(inspect_products)
            for row in win_rows:
                if expected_session_id is None and type(row.get('CurrentSessionId')) is int:
                    expected_session_id = row['CurrentSessionId']
            for row in win_rows:
                pid = int(row['ProcessId'])
                executable = row.get('ExecutablePath') or row['Name']
                processes.append((pid, int(row['ParentProcessId']), executable, row.get('CommandLine')))
                windows_rows_by_pid[pid] = row
                windows_products[pid] = (row.get('ProductName') or '').strip().casefold()
                root = row.get('CodexRoot')
                if isinstance(root, str) and _is_under_windows_root(executable, root):
                    windows_packages[pid] = ntpath.normcase(ntpath.normpath(root))
                row_session = row.get('SessionId')
                if expected_session_id is not None and row_session is not None and row_session != expected_session_id:
                    continue
                handle, started = row.get('MainWindowHandle'), row.get('StartTime')
                if type(handle) is not int or row.get('WindowLookupError'):
                    manual[pid] = 'Main-window lookup unavailable: ' + (row.get('WindowLookupError') or 'no result')
                    continue
                if type(started) is int and started > 0:
                    windows_started[pid] = started
                if handle:
                    windows_visible.add(pid)
                    if pid not in windows_started or not ntpath.isabs(executable):
                        manual[pid] = 'Process start time or executable path unavailable'
                if handle == 0:
                    # Interpreters may be writing records. Only native backends can be force stopped.
                    if ntpath.basename(executable).lower() not in native:
                        manual[pid] = 'No main window was observed'
                    elif not ntpath.isabs(executable):
                        manual[pid] = 'Process executable path unavailable'
                    elif pid not in windows_started:
                        manual[pid] = 'Process start time unavailable'
                    else:
                        windows_force[pid] = started
            if expected_session_id is None and os.getpid() in windows_rows_by_pid:
                self_session = windows_rows_by_pid[os.getpid()].get('SessionId')
                if type(self_session) is int:
                    expected_session_id = self_session
        elif platform in ('darwin', 'linux'):
            result = runner.run_command(['ps', '-ww', '-U', str(os.getuid()), '-o', 'pid=,ppid=,comm='], capture=True)
            if not result.ok:
                raise ValueError(result.stderr or 'POSIX process discovery failed')
            processes = []
            for line in (result.stdout or '').splitlines():
                pid, parent, executable = line.strip().split(None, 2)
                processes.append((int(pid), int(parent), executable, None))
        else:
            raise ValueError(f'Process observation is unavailable on {platform}')
        if not processes:
            raise ValueError('The process inventory is empty')
        if any(not isinstance(executable, str) or not executable for _, _, executable, _ in processes):
            raise ValueError('A process executable identity is unavailable')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {host: WriterObservation('unknown', str(exc)) for host in selected}

    running = {host: set() for host in selected}
    host_unknown: dict[str, list[str]] = {host: [] for host in selected}
    executables = {pid: executable for pid, _, executable, _ in processes}
    programs = {pid: ntpath.basename(executable) for pid, executable in executables.items()}
    parents = {pid: parent for pid, parent, _, _ in processes}
    ancestors = _ancestor_pids(os.getpid(), parents)
    apps = {}
    desktops = {}
    if platform == 'win32':
        # Windowed CLIs need the same instance proof as windowed desktop applications.
        desktops.update({pid: DesktopApp(executables[pid], windows_started[pid])
                         for pid in windows_visible if pid not in manual})
    desktop_pids = set()
    unknown = []
    writer_scope = frozenset(selected)
    desktop_scope = (
        affected_shutdown_hosts(desktop_hosts)
        if desktop_hosts is not None
        else frozenset(locations.PROCESS_OBSERVATION_HOSTS)
    )

    for pid, parent, executable, command in processes:
        if platform == 'darwin':
            bundle, is_bundle_exe = _macos_bundle_classification(executable)
            if bundle:
                host = MACOS_DESKTOP_BUNDLES[bundle]
                if include_desktops:
                    if desktop_hosts is None or host in desktop_hosts:
                        desktop_pids.add(pid)
                        apps[pid] = bundle
                elif host in running:
                    running[host].add(pid)
                    apps[pid] = bundle
                continue
            if is_bundle_exe:
                # Distinct non-owned macOS app bundle (e.g. Claude Code URL Handler.app):
                # never misclassify by bare executable basename (MAC-LIVE-1).
                continue

        name = ntpath.basename(executable).lower().removesuffix('.exe')
        if platform == 'win32':
            row = windows_rows_by_pid[pid]
            candidate = classify_windows_process_candidate(
                row,
                parent_executable=executables.get(parent, ''),
                codex_root=windows_packages.get(pid),
            )
            row_parent_started = windows_started.get(parent)
            row_argv = _split_windows_cmdline_tokens(command) if command else None
            row_session = row.get('SessionId')
            if expected_session_id is not None and row_session is not None and row_session != expected_session_id:
                windows_force.pop(pid, None)
                if candidate.role != 'unrelated' and candidate.host in running:
                    decision = verify_windows_process_for_action(
                        candidate,
                        row,
                        expected_session_id=expected_session_id,
                        parent_started=row_parent_started,
                        verified_argv=row_argv,
                        affected_hosts=writer_scope | (desktop_scope if include_desktops else frozenset()),
                    )
                    host_unknown[candidate.host].append(
                        f'PID {pid}: {decision.detail or "Process belongs to a different Windows session"}'
                    )
                continue
            if include_desktops and name in DESKTOP_PRODUCTS:
                desktop_allowed = desktop_hosts is None or candidate.host in desktop_hosts
                if candidate.role == 'unrelated':
                    continue
                if candidate.role == 'cli':
                    if name == 'claude' and 'claude' in running:
                        decision = verify_windows_process_for_action(
                            candidate,
                            row,
                            expected_session_id=expected_session_id,
                            parent_started=row_parent_started,
                            verified_argv=row_argv,
                            affected_hosts=writer_scope,
                        )
                        if decision.action == 'unknown':
                            windows_force.pop(pid, None)
                            host_unknown['claude'].append(f'PID {pid}: {decision.detail}')
                            continue
                        if decision.action == 'manual':
                            windows_force.pop(pid, None)
                            manual.setdefault(pid, decision.detail or 'Process verification requires manual exit')
                        running['claude'].add(pid)
                    continue
                if candidate.role == 'unknown':
                    windows_force.pop(pid, None)
                    if name == 'claude':
                        manual.setdefault(pid, 'Cannot distinguish Claude desktop from Claude Code')
                        if 'claude' in running:
                            running['claude'].add(pid)
                    elif candidate.host in running:
                        decision = verify_windows_process_for_action(
                            candidate,
                            row,
                            expected_session_id=expected_session_id,
                            parent_started=row_parent_started,
                            verified_argv=row_argv,
                            affected_hosts=writer_scope,
                        )
                        host_unknown[candidate.host].append(
                            f'PID {pid}: {decision.detail or candidate.detail or "Unverified process metadata"}'
                        )
                    continue
                windows_force.pop(pid, None)
                if candidate.role == 'helper' or (pid not in windows_visible and not command):
                    # A windowless helper may outlive its parent. With no command line only
                    # the verified package relationship below can establish a supervisor.
                    continue
                if not desktop_allowed:
                    continue
                decision = verify_windows_process_for_action(
                    candidate,
                    row,
                    expected_session_id=expected_session_id,
                    parent_started=row_parent_started,
                    verified_argv=row_argv,
                    affected_hosts=desktop_scope,
                )
                if decision.action == 'skip':
                    continue
                if decision.action == 'unknown':
                    if candidate.host in running:
                        host_unknown[candidate.host].append(f'PID {pid}: {decision.detail}')
                    continue
                desktop_pids.add(pid)
                if decision.desktop_app is not None:
                    desktops[pid] = decision.desktop_app
                    manual.pop(pid, None)
                else:
                    manual[pid] = decision.detail or manual.get(pid, 'Process start time unavailable')
                continue
            if include_desktops and candidate.role == 'desktop' and name == 'codex-computer-use':
                windows_force.pop(pid, None)
                if desktop_hosts is None or candidate.host in desktop_hosts:
                    decision = verify_windows_process_for_action(
                        candidate,
                        row,
                        expected_session_id=expected_session_id,
                        parent_started=row_parent_started,
                        verified_argv=row_argv,
                        affected_hosts=desktop_scope,
                    )
                    if decision.action == 'skip':
                        continue
                    if decision.action == 'unknown':
                        if candidate.host in running:
                            host_unknown[candidate.host].append(f'PID {pid}: {decision.detail}')
                        continue
                    desktop_pids.add(pid)
                    if decision.desktop_app is not None:
                        desktops[pid] = decision.desktop_app
                        manual.pop(pid, None)
                    else:
                        manual[pid] = decision.detail or manual.get(pid, 'Process start time unavailable')
                continue
            if candidate.role == 'daemon' and candidate.host in running:
                windows_force.pop(pid, None)
                decision = verify_windows_process_for_action(
                    candidate,
                    row,
                    expected_session_id=expected_session_id,
                    parent_started=row_parent_started,
                    verified_argv=row_argv,
                    affected_hosts=writer_scope,
                )
                if decision.action == 'unknown':
                    host_unknown[candidate.host].append(f'PID {pid}: {decision.detail}')
                    continue
                running[candidate.host].add(pid)
                manual.setdefault(pid, decision.detail or 'Daemon lifecycle is owned by its host app or participant')
                continue
            if candidate.role == 'desktop' and not include_desktops and candidate.host in running and name != 'chatgpt':
                decision = verify_windows_process_for_action(
                    candidate,
                    row,
                    expected_session_id=expected_session_id,
                    parent_started=row_parent_started,
                    verified_argv=row_argv,
                    affected_hosts=writer_scope,
                )
                if decision.desktop_app is not None:
                    running[candidate.host].add(pid)
                elif decision.action == 'manual':
                    windows_force.pop(pid, None)
                    running[candidate.host].add(pid)
                    manual.setdefault(pid, decision.detail or 'Process verification requires manual exit')
                elif decision.action == 'unknown':
                    windows_force.pop(pid, None)
                    host_unknown[candidate.host].append(f'PID {pid}: {decision.detail}')
                continue
            if candidate.role == 'unknown':
                if name == 'claude' and not inspect_products:
                    pass  # ProductName was not queried for native-only inventory; fall through.
                else:
                    windows_force.pop(pid, None)
                    if candidate.host in running:
                        decision = verify_windows_process_for_action(
                            candidate,
                            row,
                            expected_session_id=expected_session_id,
                            parent_started=row_parent_started,
                            verified_argv=row_argv,
                            affected_hosts=writer_scope,
                        )
                        host_unknown[candidate.host].append(
                            f'PID {pid}: {decision.detail or candidate.detail or "Unverified process metadata"}'
                        )
                    continue
            if candidate.role == 'cli' and candidate.host in running:
                decision = verify_windows_process_for_action(
                    candidate,
                    row,
                    expected_session_id=expected_session_id,
                    parent_started=row_parent_started,
                    verified_argv=row_argv,
                    affected_hosts=writer_scope,
                )
                if decision.action == 'unknown':
                    windows_force.pop(pid, None)
                    host_unknown[candidate.host].append(f'PID {pid}: {decision.detail}')
                    continue
                if decision.action == 'manual':
                    windows_force.pop(pid, None)
                    manual.setdefault(pid, decision.detail or 'Process verification requires manual exit')
                running[candidate.host].add(pid)
                continue

        if include_desktops and platform == 'linux' and name in DESKTOP_PRODUCTS:
            try:
                if linux_desktops is None:
                    linux_desktops = _linux_desktop_executables()
                instance = _linux_process(pid)
                if Path(instance.identity) in linux_desktops:
                    if not any(arg.startswith('--type=') for arg in _process_argv(pid, platform)[1:]):
                        host_for_name = DESKTOP_PRODUCT_HOST.get(name)
                        if desktop_hosts is None or host_for_name in desktop_hosts:
                            desktop_pids.add(pid)
                            desktops[pid] = instance
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, ValueError, IndexError) as exc:
                manual[pid] = str(exc)
                desktop_pids.add(pid)
                continue

        for host in locations.NATIVE_HOOK_PLATFORMS:
            if name == host or name.startswith((host + ' helper', host + ' (')):
                if host in running:
                    running[host].add(pid)

    for pid, _, executable, command in processes:
        name = ntpath.basename(executable).lower().removesuffix('.exe')
        if not _is_script_runtime_name(name):
            if (platform == 'win32' and 'aside' in host_unknown and managed_watchers
                    and isinstance(command, str) and '--watch-profile' in command
                    and _references_aside_watcher(_split_windows_cmdline_tokens(command), managed_watchers, windows=True)):
                host_unknown['aside'].append(f'PID {pid}: unverified Aside watcher interpreter')
            continue
        other_windows_session = False
        if platform == 'win32':
            row_session = windows_rows_by_pid[pid].get('SessionId')
            if expected_session_id is not None and row_session is not None and row_session != expected_session_id:
                other_windows_session = True
                if not command and row_session == 0:
                    continue
        try:
            argv = (
                _split_windows_cmdline_tokens(command)
                if platform == 'win32' and command
                else _process_argv(pid, platform)
                if platform != 'win32'
                else []
            )
            if not argv:
                raise ValueError('Process arguments are unavailable')
        except (FileNotFoundError, ProcessLookupError):
            continue  # This process exited between the inventory and its argument read.
        except (OSError, ValueError) as exc:
            unknown.append(f'PID {pid}: {exc}')
            continue
        args = argv[1:] if name == 'node' else _strip_python_options(argv[1:])
        host, script_name, matched = _attribute_script_host(argv, name, args)
        if not matched:
            # A plausible adapter with no verified owner cannot be stopped or counted as absent.
            if 'aside' in host_unknown and _references_aside_watcher(args, managed_watchers, windows=platform == 'win32'):
                host_unknown['aside'].append(f'PID {pid}: unverified Aside watcher script')
            if args:
                spelling = _norm_slash_path(args[0]).lower()
                for possible, suffixes in (('antigravity', _MANAGED_ANTIGRAVITY_SCRIPT_SUFFIXES),
                                            ('aside', _MANAGED_ASIDE_SCRIPT_SUFFIXES)):
                    if possible in host_unknown and spelling.endswith(suffixes):
                        host_unknown[possible].append(f'PID {pid}: unverified {possible} adapter path')
            continue
        if (
            exclude_managed_watchers
            and host == 'aside'
            and not other_windows_session
            and _is_managed_aside_watcher(argv, pid, managed_watchers, windows_row=windows_rows_by_pid.get(pid))
        ):
            continue
        if host in running:
            if other_windows_session:
                windows_force.pop(pid, None)
                host_unknown[host].append(
                    f'PID {pid}: {ntpath.basename(executable)} ({script_name}) belongs to a different Windows session'
                )
            else:
                if host == 'aside' and '--watch-profile' in args and exclude_managed_watchers:
                    manual[pid] = 'Cannot verify the active Aside watcher registration'
                running[host].add(pid)
                programs[pid] = f'{ntpath.basename(executable)} ({script_name})'
        elif host not in locations.PROCESS_OBSERVATION_HOSTS:
            unknown.append(f'PID {pid}: the ledger CLI host binding is unavailable')

    if platform == 'win32' and 'codex' in running:
        for backend in sorted(running['codex']):
            owners = _windows_codex_owners(backend, executables, parents, windows_packages)
            if not owners:
                continue
            # Windows retains the original parent PID even after that PID has been recycled.
            chain = [backend, *owners]
            if (any(pid not in windows_started for pid in chain)
                    or any(windows_started[parent] > windows_started[child] for child, parent in zip(chain, owners))):
                manual[backend] = 'Cannot verify the Codex desktop process that restarts this backend'
                windows_force.pop(backend, None)
                continue
            for index in reversed(range(len(owners))):
                owner = owners[index]
                windows_owners.setdefault(owner, set()).update(chain[:index + 1])
                if include_desktops:
                    desktop_pids.add(owner)
                    desktops[owner] = DesktopApp(executables[owner], windows_started[owner],
                                                 windowless=owner not in windows_visible)
                else:
                    windows_force[owner] = windows_started[owner]
                manual.pop(owner, None)
        if not include_desktops:
            running['codex'].update(windows_owners)

    # Show the path when the user must distinguish standalone executables with the same name.
    bundled = {pid for descendants in windows_owners.values() for pid in descendants}
    for pid in windows_force.keys() - windows_owners.keys() - bundled:
        programs[pid] = executables[pid]

    # Cover bundled helpers with their app. External CLIs and orphaned helpers stay independent.
    if apps:
        for pids in running.values():
            for pid in pids - apps.keys():
                for owner in apps.keys() & _ancestor_pids(pid, parents):
                    if Path(executables[pid]).is_relative_to(Path(executables[owner]).parents[2]):
                        pids.remove(pid)
                        break
        if include_desktops:
            times = _macos_launch_times(apps)
            for pid, bundle in apps.items():
                if pid in times:
                    desktops[pid] = DesktopApp(bundle, times[pid])
                else:
                    manual[pid] = 'Application launch time unavailable'
    if desktop_pids:
        running['desktop'] = desktop_pids
    return {host: WriterObservation('running',
                                   '; '.join(f'PID {pid}: {manual[pid]}' for pid in sorted(pids & manual.keys()))
                                   or 'Observed application or ledger CLI processes', tuple(sorted(pids)),
                                   tuple((pid, programs[pid]) for pid in sorted(pids)),
                                   tuple(sorted(pids & ancestors)),
                                   tuple(sorted(pids & manual.keys())),
                                   {pid: desktops[pid] for pid in desktops.keys() & pids},
                                   {pid: windows_force[pid] for pid in windows_force.keys() & pids},
                                   {pid: tuple(sorted(children)) for pid, children in windows_owners.items()
                                    if pid in pids}) if pids
            else WriterObservation('unknown', f'The {host} host adapter is unavailable') if host not in locations.PROCESS_OBSERVATION_HOSTS
            else WriterObservation('unknown', '; '.join([*host_unknown.get(host, ()), *unknown])) if (host_unknown.get(host) or unknown)
            else WriterObservation('absent', 'No host or participating ledger CLI process was observed')
            for host, pids in running.items()}


def request_writer_termination(pids, *, desktop_apps: dict[int, DesktopApp] | None = None,
                               force_desktops: bool = False,
                               windows_force: dict[int, int] | None = None,
                               windows_owners: dict[int, tuple[int, ...]] | None = None,
                               platform: str | None = None) -> dict[int, str]:
    """Request exit of approved PIDs and return per-PID request failures.

    The caller obtains separate consent for surviving desktop instances and for windowless
    Windows backends. An empty result does not prove exit.
    """
    selected = tuple(pids)
    if any(type(pid) is not int or pid <= 0 for pid in selected):
        raise ValueError('Termination requests require positive integer PIDs')
    platform = sys.platform if platform is None else platform
    if platform not in ('darwin', 'linux', 'win32'):
        raise ValueError(f'Process termination requests are unavailable on {platform}')
    desktop_apps = desktop_apps or {}
    if ((force_desktops and set(selected) != desktop_apps.keys()) or
            any(type(pid) is not int or pid not in selected or not isinstance(app, DesktopApp)
                or type(app.started) is not int or app.started <= 0 or not app.identity
                for pid, app in desktop_apps.items())):
        raise ValueError('Desktop exit requires the approved application instances')
    windows_force = windows_force or {}
    if windows_force and (platform != 'win32' or desktop_apps.keys() & windows_force.keys() or any(
            type(pid) is not int or pid not in selected or type(start) is not int or start <= 0
            for pid, start in windows_force.items())):
        raise ValueError('Forced termination requires approved Windows PIDs and creation times')
    if platform == 'win32' and set(selected) != (desktop_apps.keys() | windows_force.keys()):
        raise ValueError('Windows termination requires the approved process creation time for every PID')
    if platform == 'win32' and not force_desktops and any(app.windowless for app in desktop_apps.values()):
        raise ValueError('Normal exit requires a main window')
    windows_owners = windows_owners or {}
    if any(type(pid) is not int or pid not in desktop_apps for pid in windows_owners):
        raise ValueError('Desktop owners require explicit approval and a creation time')
    failures = {}
    deferred = set()
    for pid in dict.fromkeys((*windows_owners, *selected)):
        if pid in deferred:
            continue
        app = desktop_apps.get(pid)
        try:
            if platform == 'win32':
                action = ''
                if app or pid in windows_force:
                    # Hold the handle across the identity check and the one approved action.
                    started = app.started if app else windows_force[pid]
                    action = ('$null = $process.Handle; '
                              f'if ($process.StartTime.ToFileTimeUtc() -ne {started}L) '
                              '{throw "Process identity changed"}; ')
                    if app:
                        action += 'if ($process.Path -ne $env:GHOST_ALICE_DESKTOP_EXE) {throw "Desktop identity changed"}; '
                    if not app or app.windowless:
                        action += 'if ($process.MainWindowHandle -ne [IntPtr]::Zero) {throw "Window state changed"}; '
                if force_desktops or pid in windows_force:
                    action += ('if (-not $process.HasExited) {$process.Kill()}; '
                               'if (-not $process.WaitForExit(3000)) {throw "Process did not exit"}')
                else:
                    action += ('if ($process.HasExited) {exit 0}; '
                               'if ($process.MainWindowHandle -eq [IntPtr]::Zero) {exit 20}; '
                               'if (-not $process.CloseMainWindow()) {exit 21}')
                command = (f'try {{$process = Get-Process -Id {pid} -ErrorAction Stop}} '
                           'catch {if ($_.FullyQualifiedErrorId -like "NoProcessFoundForGivenId*") {exit 0}; '
                           '[Console]::Error.WriteLine($_.Exception.Message); exit 1}; '
                           f'try {{{action}}} '
                           'catch {[Console]::Error.WriteLine($_.Exception.Message); exit 1}')
                result = _windows_process_command(command, executable=app.identity if app else None)
                if result.returncode in (20, 21) and app and not force_desktops:
                    failures[pid] = report.message('shutdown_no_window' if result.returncode == 20
                                                   else 'shutdown_window_declined')
                elif not result.ok:
                    failures[pid] = ((result.stderr or '').strip() or (result.stdout or '').strip()
                                     or f'Exit request failed with code {result.returncode}')
            elif platform == 'darwin' and app:
                # NSRunningApplication targets a live instance; lookup cannot launch the app.
                script = """ObjC.import('AppKit')
function run([pid, bundle, started]) {
    const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(pid))
    if (app.isNil()) return
    if (ObjC.unwrap(app.bundleIdentifier) !== bundle || app.launchDate.isNil() ||
        Math.round(app.launchDate.timeIntervalSince1970 * 1000) !== Number(started))
        throw Error('Application identity changed')
    if (!app.%s) throw Error('Application exit request failed')
}""" % ('forceTerminate' if force_desktops else 'terminate')
                result = runner.run_command(['/usr/bin/osascript', '-l', 'JavaScript', '-e', script,
                                             str(pid), app.identity, str(app.started)], capture=True)
                if not result.ok:
                    failures[pid] = (result.stderr or result.stdout or 'Application quit request failed').strip()
            elif platform == 'linux' and app:
                if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
                    raise OSError('This system cannot signal a desktop process by file descriptor')
                fd = os.pidfd_open(pid)
                try:
                    if _linux_process(pid) != app:
                        raise OSError('Application identity changed')
                    signal.pidfd_send_signal(fd, signal.SIGKILL if force_desktops else signal.SIGTERM)
                finally:
                    os.close(fd)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # This process exited after the caller's observation.
        except (OSError, ValueError, IndexError) as exc:
            failures[pid] = str(exc) or type(exc).__name__
        if force_desktops and pid in windows_owners and pid in failures:
            deferred.update(windows_owners[pid])
    return failures


def confirm_project_trust(platforms: list[str], *, project_root: Path | None = None) -> str:
    """Ask once in the interactive parent before changing an existing Codex untrusted project."""
    if 'codex' not in platforms:
        return ''
    from install_hooks import _default_destination, _codex_project_trust_state_in_content, _read_text_file
    fallback = project_root if project_root is not None else source.resolve_source().root
    project = str(Path(_default_destination('codex', project_root=fallback).project_root).resolve())
    config = locations.codex_home() / 'config.toml'
    if _codex_project_trust_state_in_content(_read_text_file(config), project) != 'untrusted':
        return ''
    report.info(f'Codex project {project} is untrusted in {config}.')
    if source.interactive():
        try:
            answer = terminal.read_answer('Change this project to trusted? [y/N]: ')
            if answer is not None and answer.strip().lower() in ('y', 'yes'):
                return project
        except (OSError, ValueError) as exc:
            report.warn(report.message('terminal_input_unavailable', cause=exc))
    report.info('The installer will keep the untrusted project setting.')
    return ''


def codex_bootstrap_source() -> Path:
    return runner.REPO_ROOT / "platforms" / "codex" / "AGENTS.md"


def codex_loader_source() -> Path:
    return runner.REPO_ROOT / "platforms" / "codex" / "bootstrap.md"


def claude_bootstrap_source() -> Path:
    return runner.REPO_ROOT / "platforms" / "claude" / "CLAUDE.md"


def install_hooks(ctx: "Context", action: str, platform: str, *, backup_sources=None):
    """`install_hooks.py --core-source-root --platform --hook-shared-dir --skills-dir
    [--visibility] [--uninstall|--status] [--addon-source ...]`; install
    defaults visibility to `dynamic`; status and doctor pass no visibility."""
    report.emit("")
    report.info(f"Agent hook {action}... ({HOOK_ACTION_LABEL})")
    from install_hooks import HookStatus, STATUS_LABELS
    def failed(message):
        report.error(message)
        return HookStatus(platform, 'HOOK_ACTION_ERROR', STATUS_LABELS['error'], 'error',
                          {'action': action, 'items': [], 'errors': [message]})
    hook_py = runner.REPO_ROOT / "_shared" / "install_hooks.py"
    if not hook_py.is_file():
        return failed(f"install_hooks.py not found: {hook_py}")
    if action == "uninstall":
        from install_hooks import uninstall_hook
        return uninstall_hook(platform, backup_sources=backup_sources)
    args = ["--platform", platform,
            "--hook-shared-dir", str(locations.runtime_shared_dir()), "--skills-dir", str(ctx.skills_dir)]
    if action == "install":
        args.extend(["--core-source-root", str(runner.REPO_ROOT), "--visibility", ctx.options.visibility or "dynamic"])
    elif action == "status":
        args.append("--status")
    args.extend(addons.selection_args(ctx.addon_sources, ctx.addon_ids, "--addon-source"))
    result = runner.run_tool('_shared/install_hooks.py', *args, '--format', 'json', capture=True,
                             env={'GHOST_ALICE_PROJECT_ROOT': str(source.resolve_source().root)})
    if result.stderr:
        report.emit(result.stderr.rstrip('\n'))
    try:
        payload = json.loads(result.stdout or '')
        row = payload['results'][platform]
        status = HookStatus(**row)
        allowed = {'install': {'installed', 'already', 'skipped', 'error'},
                   'status': {'installed', 'missing', 'skipped', 'error'}}[action]
        if (status.platform != platform or status.legacy_status not in allowed
                or not isinstance(status.details, dict)
                or (action != 'status' and status.details.get('action') != action)
                or not isinstance(status.status_token, str) or not status.status_token
                or not isinstance(status.status_label, str)
                or not isinstance(status.details.get('items', []), list)
                or not isinstance(status.details.get('errors', []), list)
                or type(payload['returncode']) is not int
                or payload['returncode'] != result.returncode
                or (result.returncode == 0) != (status.legacy_status != 'error')):
            raise ValueError('inconsistent hook result')
    except (ValueError, KeyError, TypeError) as error:
        return failed(f'Hook {action} returned an invalid result: {error}')
    return status


def _merge_block(args: list[str], failure: str, proposed_prefix: str, updated: str) -> bool:
    result = runner.run_tool(GLOBAL_RULE_BLOCKS, *args, capture=True)
    if result.stderr:
        report.emit(result.stderr.rstrip("\n"))
    if not result.ok:
        report.error(failure)
        return False
    output = (result.stdout or "").strip()
    if output.startswith("proposed:"):
        report.warn(f"{proposed_prefix}: {output[len('proposed:'):]}")
    else:
        report.ok(updated)
    return True


def ensure_claude_bootstrap(ctx: "Context") -> bool:
    """`global_rule_blocks.py claude-merge --source --dest --proposed`; `proposed:` → warning."""
    claude_home = locations.claude_home()
    rules = claude_home / "CLAUDE.md"
    claude_home.mkdir(parents=True, exist_ok=True)
    return _merge_block(["claude-merge", "--source", str(claude_bootstrap_source()),
                         "--dest", str(rules), "--proposed", f"{rules}.ghost-alice-proposed"],
                        "Claude CLAUDE.md block merge failed; aborting install",
                        "Claude CLAUDE.md has no Ghost-ALICE block; proposed file available",
                        "Claude CLAUDE.md bootstrap block updated")


def ensure_codex_bootstrap(ctx: "Context") -> bool:
    """`global_rule_blocks.py codex-merge --source --loader --dest --proposed`."""
    codex_home = locations.codex_home()
    agents = codex_home / "AGENTS.md"
    codex_home.mkdir(parents=True, exist_ok=True)
    return _merge_block(["codex-merge", "--source", str(codex_bootstrap_source()),
                         "--loader", str(codex_loader_source()),
                         "--dest", str(agents), "--proposed", f"{agents}.ghost-alice-proposed"],
                        "Codex AGENTS.md block merge failed; aborting install",
                        "Codex AGENTS.md has no Ghost-ALICE block; proposed file available",
                        "Codex AGENTS.md bootstrap block updated")


def _remove_block(args: list[str], failure: str, removed: str, updated: str, require_change: bool) -> bool:
    result = runner.run_tool(GLOBAL_RULE_BLOCKS, *args, capture=True)
    if result.stderr:
        report.emit(result.stderr.rstrip("\n"))
    if not result.ok:
        report.warn(failure)
        return False
    output = (result.stdout or "").strip()
    if output.startswith("removed:"):
        report.ok(removed)
        return True
    if output.startswith("updated:"):
        report.ok(updated)
        return True
    return not require_change


def remove_claude_bootstrap(ctx: "Context", require_change: bool = False) -> bool:
    """`global_rule_blocks.py claude-remove --dest`; result prefixes decide the message."""
    rules = locations.claude_home() / "CLAUDE.md"
    if not rules.is_file():
        return not require_change
    return _remove_block(["claude-remove", "--dest", str(rules)], "Claude CLAUDE.md block removal failed",
                         "Claude CLAUDE.md bootstrap removed",
                         "Claude CLAUDE.md Ghost-ALICE block removed; content outside the block preserved", require_change)


def remove_claude_bootstrap_if_unused(ctx: "Context", skills_root: Path) -> bool:
    from installer import selection

    if selection.has_managed_installs(skills_root, ctx.platform) is not False:
        return False
    return remove_claude_bootstrap(ctx, True)


def remove_codex_bootstrap_if_unused(ctx: "Context", skills_root: Path) -> bool:
    from installer import selection

    if selection.has_managed_installs(skills_root, ctx.platform) is not False:
        return False
    codex_home = locations.codex_home()
    agents = codex_home / "AGENTS.md"
    if not agents.is_file() and not (codex_home / "ghost-alice-governance.md").is_file():
        return False
    return _remove_block(["codex-remove", "--dest", str(agents)], "Codex AGENTS.md block removal failed",
                         "Codex AGENTS.md bootstrap removed",
                         "Codex AGENTS.md Ghost-ALICE block removed; content outside the block preserved", True)


def sync_commands(ctx: "Context", mode: str = "sync", target: str = "all") -> int:
    """`commands_sync.py <catalog> <checkout .claude/commands> <mode> <target>`; a missing catalog is a warning."""
    catalog = runner.REPO_ROOT / "skill-catalog" / "skills.json"
    if not catalog.is_file():
        report.warn(f"skills.json not found: {catalog}")
        return 1
    claude_dir = runner.REPO_ROOT / ".claude" / "commands"
    return runner.run_tool("_shared/commands_sync.py", str(catalog), str(claude_dir), mode, target).returncode

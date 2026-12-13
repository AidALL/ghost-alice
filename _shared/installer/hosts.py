"""What the installer registers in the host: hooks, managed rule blocks and command wrappers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import ntpath
import os
import plistlib
import re
import shlex
import signal
import sys
from typing import TYPE_CHECKING
from xml.parsers.expat import ExpatError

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
MACOS_HOST_BUNDLES = {'com.openai.codex': 'codex', 'com.anthropic.claudefordesktop': 'claude'}


@dataclass(frozen=True)
class WriterObservation:
    """A host/CLI process observation, not authority to stop a process or move its records."""

    state: str
    detail: str = ''
    pids: tuple[int, ...] = ()
    programs: tuple[tuple[int, str], ...] = ()
    ancestor_pids: tuple[int, ...] = ()
    manual_pids: tuple[int, ...] = ()
    macos_apps: dict[int, str] = field(default_factory=dict)
    windows_force: dict[int, int] = field(default_factory=dict)  # PID -> exact creation FILETIME
    # Desktop supervisors in shutdown order, each with the PIDs it can restart.
    windows_owners: dict[int, tuple[int, ...]] = field(default_factory=dict)


def _macos_host_bundle(executable: str) -> str | None:
    """Identify the bundle's main executable regardless of the app's installed name or location."""
    if '/Contents/MacOS/' not in executable:
        return None
    path = Path(executable)
    contents = path.parent.parent
    if not path.is_absolute() or path.parent.name != 'MacOS' or contents.name != 'Contents' or contents.parent.suffix != '.app':
        return None
    try:
        with (contents / 'Info.plist').open('rb') as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
        return None
    if isinstance(info, dict) and info.get('CFBundleExecutable') == path.name:
        identifier = info.get('CFBundleIdentifier')
        if isinstance(identifier, str) and identifier in MACOS_HOST_BUNDLES:
            return identifier
    return None


def _ancestor_pids(pid: int, parents: dict[int, int]) -> set[int]:
    result = set()
    while pid and pid not in result:
        result.add(pid)
        pid = parents.get(pid, 0)
    return result


def _windows_codex_owners(pid: int, executables: dict[int, str], parents: dict[int, int]) -> list[int]:
    """Follow only the desktop and utility processes that own this packaged Codex backend."""
    backend = ntpath.normcase(executables[pid])
    if not backend.endswith(r'\app\resources\codex.exe'):
        return []
    app = ntpath.dirname(ntpath.dirname(backend))
    package = ntpath.dirname(app)
    if (not ntpath.isabs(package) or ntpath.basename(ntpath.dirname(package)) != 'windowsapps'
            or not re.fullmatch(r'openai\.codex_[0-9.]+_(x64|x86|arm64)__2p2nqsd0c76g0', ntpath.basename(package))):
        return []
    desktop = ntpath.join(app, 'chatgpt.exe')
    owners = []
    parent = parents.get(pid)
    while parent and parent not in owners and ntpath.normcase(executables.get(parent, '')) == desktop:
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


def _windows_process_command(command: str) -> runner.ToolResult:
    # The console code page and Python's default pipe encoding can differ on Windows.
    command = '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); ' + command
    return runner.run_command(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                              capture=True, encoding='utf-8')


def observe_writers(platforms, *, platform: str | None = None) -> dict[str, WriterObservation]:
    """Observe supported host processes and surviving host ledger/hook CLIs.

    The OS inventory covers the current POSIX user or Windows session. Missing CLI identity remains
    unknown. This snapshot neither tracks process history nor proves that no writer can start after
    the observation; the caller owns the common waiting policy.
    """
    selected = tuple(dict.fromkeys(platforms))
    if not selected:
        return {}
    platform = sys.platform if platform is None else platform
    manual = {}
    windows_force = {}
    windows_started = {}
    windows_owners = {}
    try:
        if platform == 'win32':
            command = ('$session = (Get-Process -Id $PID).SessionId; '
                       'Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {$_.SessionId -eq $session} | '
                       'ForEach-Object {$row = $_; $handle = $null; $started = $null; $failure = $null; '
                       'try {$proc = Get-Process -Id $row.ProcessId -ErrorAction Stop; '
                       '$handle = $proc.MainWindowHandle.ToInt64(); '
                       'if (($handle -eq 0 -or $row.Name -eq "ChatGPT.exe") -and $proc.SessionId -eq $session '
                       '-and ($proc.ProcessName + ".exe") -eq $row.Name) {'
                       '$started = $proc.StartTime.ToFileTimeUtc()}} '
                       'catch {$failure = $_.Exception.Message}; '
                       '[pscustomobject]@{ProcessId=$row.ProcessId; ParentProcessId=$row.ParentProcessId; '
                       'Name=$row.Name; ExecutablePath=$row.ExecutablePath; CommandLine=$row.CommandLine; '
                       'MainWindowHandle=$handle; StartTime=$started; WindowLookupError=$failure}} | ConvertTo-Json -Compress')
            result = _windows_process_command(command)
            if not result.ok:
                raise ValueError(result.stderr or 'Windows process discovery failed')
            rows = json.loads(result.stdout or '')
            rows = [rows] if isinstance(rows, dict) else rows
            processes = []
            native = {host + '.exe' for host in hook_definitions.SUPPORTED_PLATFORMS}
            for row in rows:
                pid = int(row['ProcessId'])
                executable = row.get('ExecutablePath') or row['Name']
                processes.append((pid, int(row['ParentProcessId']), executable, row.get('CommandLine')))
                handle, started = row.get('MainWindowHandle'), row.get('StartTime')
                if type(handle) is not int or row.get('WindowLookupError'):
                    manual[pid] = 'Main-window lookup unavailable: ' + (row.get('WindowLookupError') or 'no result')
                    continue
                if type(started) is int and started > 0:
                    windows_started[pid] = started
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
    executables = {pid: executable for pid, _, executable, _ in processes}
    programs = {pid: ntpath.basename(executable) for pid, executable in executables.items()}
    parents = {pid: parent for pid, parent, _, _ in processes}
    ancestors = _ancestor_pids(os.getpid(), parents)
    apps = {}
    unknown = []
    for pid, _, executable, _ in processes:
        if platform == 'darwin':
            bundle = _macos_host_bundle(executable)
            if bundle:
                host = MACOS_HOST_BUNDLES[bundle]
                if host in running:
                    running[host].add(pid)
                    apps[pid] = bundle
                continue
        name = ntpath.basename(executable).lower().removesuffix('.exe')
        for host in hook_definitions.SUPPORTED_PLATFORMS:
            if name == host or name.startswith((host + ' helper', host + ' (')):
                if host in running:
                    running[host].add(pid)
    for pid, _, executable, command in processes:
        name = ntpath.basename(executable).lower().removesuffix('.exe')
        if not re.fullmatch(r'python(?:w|3(?:\.[0-9]+)?)?|node', name):
            continue
        try:
            argv = ([arg.strip('"') for arg in shlex.split(command, posix=False)]
                    if platform == 'win32' and command else _process_argv(pid, platform)
                    if platform != 'win32' else [])
            if not argv:
                raise ValueError('Process arguments are unavailable')
        except (FileNotFoundError, ProcessLookupError):
            continue  # This process exited between the inventory and its argument read.
        except (OSError, ValueError) as exc:
            unknown.append(f'PID {pid}: {exc}')
            continue
        args = argv[1:]
        if name != 'node':
            # -W/-X consume the rest of their option group, or the next argument.
            # -c/-m start a different execution form rather than a script path.
            while args and args[0].startswith('-'):
                option = args[0]
                argument_option = re.search('[cmWX]', option[1:]) if not option.startswith('--') else None
                if option == '-' or (argument_option and argument_option.group() in ('c', 'm')):
                    break
                separate_value = (option == '--check-hash-based-pycs' or
                                  (argument_option and argument_option.end() == len(option) - 1))
                args = args[2:] if separate_value else args[1:]
                if option == '--':
                    break
        if not args:
            continue
        script = args[0].replace('\\', '/')
        if name == 'node' and ntpath.basename(script) in hook_definitions.SUPPORTED_PLATFORMS:
            host = ntpath.basename(script)
        elif script.endswith('/@openai/codex/bin/codex.js'):
            host = 'codex'
        elif script.endswith('/@anthropic-ai/claude-code/cli.js'):
            host = 'claude'
        elif ntpath.basename(script) == 'hook_profile_gate.py':
            parsed = hook_definitions.parse_hook_runner_command(shlex.join([argv[0], *args]))
            host = (parsed or {}).get('platform')
        elif ntpath.basename(script) in (ledger_access.LEDGER_PATH.name, 'session_intent_analyzer_hook.py',
                                       'session_check_cache.py', 'claude_stop_verification_hook.py',
                                       'pending_merge_precheck_hook.py', 'io_trace_hook.py',
                                       'response_route.py', 'context_lifecycle.py',
                                       'completion_assessment.py', 'source_lookup.py'):
            # A parent app does not establish the CLI's environment-bound or default record host.
            host = next((arg.split('=', 1)[1] for arg in args[1:] if arg.startswith('--platform=')), None)
            if '--platform' in args:
                index = args.index('--platform') + 1
                host = args[index] if index < len(args) else None
        else:
            continue
        if host in running:
            running[host].add(pid)
            programs[pid] = f'{ntpath.basename(executable)} ({ntpath.basename(script)})'
        elif host not in hook_definitions.SUPPORTED_PLATFORMS:
            unknown.append(f'PID {pid}: the ledger CLI host binding is unavailable')
    if platform == 'win32' and 'codex' in running:
        for backend in sorted(running['codex']):
            owners = _windows_codex_owners(backend, executables, parents)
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
                windows_force[owner] = windows_started[owner]
                manual.pop(owner, None)
        running['codex'].update(windows_owners)

    # Show the path when the user must distinguish standalone executables with the same name.
    bundled = {pid for descendants in windows_owners.values() for pid in descendants}
    for pid in windows_force.keys() - windows_owners.keys() - bundled:
        programs[pid] = executables[pid]

    # Cover bundled helpers with their app. External CLIs and orphaned helpers stay independent.
    for host, pids in running.items():
        host_apps = apps.keys() & pids
        if host_apps:
            for pid in pids - host_apps:
                for owner in host_apps & _ancestor_pids(pid, parents):
                    if Path(executables[pid]).is_relative_to(Path(executables[owner]).parents[2]):
                        pids.remove(pid)
                        break
    return {host: WriterObservation('running',
                                   '; '.join(f'PID {pid}: {manual[pid]}' for pid in sorted(pids & manual.keys()))
                                   if platform == 'win32' else 'Observed host or ledger CLI processes', tuple(sorted(pids)),
                                   tuple((pid, programs[pid]) for pid in sorted(pids)),
                                   tuple(sorted(pids & ancestors)),
                                   tuple(sorted(pids & manual.keys())),
                                   {pid: apps[pid] for pid in apps.keys() & pids},
                                   {pid: windows_force[pid] for pid in windows_force.keys() & pids},
                                   {pid: tuple(sorted(children)) for pid, children in windows_owners.items()
                                    if pid in pids}) if pids
            else WriterObservation('unknown', f'The {host} host adapter is unavailable') if host not in hook_definitions.SUPPORTED_PLATFORMS
            else WriterObservation('unknown', '; '.join(unknown)) if unknown
            else WriterObservation('absent', 'No host or participating ledger CLI process was observed')
            for host, pids in running.items()}


def request_writer_termination(pids, *, macos_apps: dict[int, str] | None = None,
                               windows_force: dict[int, int] | None = None,
                               windows_owners: dict[int, tuple[int, ...]] | None = None,
                               platform: str | None = None) -> dict[int, str]:
    """Request exit of approved PIDs and return per-PID request failures.

    Only explicitly approved Windows backends and their desktop owners may be killed. The caller owns
    confirmation and subsequent observation. An empty result does not prove exit.
    """
    selected = tuple(pids)
    if any(type(pid) is not int or pid <= 0 for pid in selected):
        raise ValueError('Termination requests require positive integer PIDs')
    platform = sys.platform if platform is None else platform
    if platform not in ('darwin', 'linux', 'win32'):
        raise ValueError(f'Process termination requests are unavailable on {platform}')
    windows_force = windows_force or {}
    if windows_force and (platform != 'win32' or any(
            type(pid) is not int or pid not in selected or type(start) is not int or start <= 0
            for pid, start in windows_force.items())):
        raise ValueError('Forced termination requires approved Windows PIDs and creation times')
    windows_owners = windows_owners or {}
    if any(type(pid) is not int or pid not in windows_force for pid in windows_owners):
        raise ValueError('Desktop owners require explicit approval and a creation time')
    failures = {}
    deferred = set()
    for pid in dict.fromkeys((*windows_owners, *selected)):
        if pid in deferred:
            continue
        try:
            if platform == 'win32':
                if pid in windows_force:
                    # Hold the handle across the identity check and exit. A desktop close
                    # may only hide the window in the tray, leaving its supervisor alive.
                    action = ('$null = $process.Handle; '
                              f'if ($process.StartTime.ToFileTimeUtc() -ne {windows_force[pid]}L) '
                              '{throw "Process identity changed"}; ')
                    if pid in windows_owners:
                        action += ('if ($process.ProcessName -ne "ChatGPT") {throw "Desktop identity changed"}; '
                                   'if ($process.MainWindowHandle -ne [IntPtr]::Zero -and $process.CloseMainWindow() '
                                   '-and $process.WaitForExit(2500)) {exit 0}; ')
                    else:
                        action += 'if ($process.MainWindowHandle -ne [IntPtr]::Zero) {throw "Window state changed"}; '
                    action += ('if (-not $process.HasExited) {$process.Kill()}; '
                               'if (-not $process.WaitForExit(3000)) {throw "Process did not exit"}')
                else:
                    action = ('if (-not $process.CloseMainWindow()) {'
                              'throw "No main window accepted a close request; close this program manually"}')
                command = (f'try {{$process = Get-Process -Id {pid} -ErrorAction Stop}} '
                           'catch {if ($_.FullyQualifiedErrorId -like "NoProcessFoundForGivenId*") {exit 0}; '
                           'Write-Error $_; exit 1}; '
                           f'try {{{action}}} '
                           'catch {Write-Error $_; exit 1}')
                result = _windows_process_command(command)
                if not result.ok:
                    failures[pid] = ((result.stderr or '').strip() or (result.stdout or '').strip()
                                     or f'Exit request failed with code {result.returncode}')
            elif platform == 'darwin' and macos_apps and pid in macos_apps:
                # NSRunningApplication targets a live instance; lookup cannot launch the app.
                script = """ObjC.import('AppKit')
function run([pid, bundle]) {
    const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(pid))
    if (app.isNil()) return
    if (ObjC.unwrap(app.bundleIdentifier) !== bundle) throw Error('Application identity changed')
    if (!app.terminate) throw Error('Application declined the quit request')
}"""
                result = runner.run_command(['/usr/bin/osascript', '-l', 'JavaScript', '-e', script,
                                             str(pid), macos_apps[pid]], capture=True)
                if not result.ok:
                    failures[pid] = (result.stderr or result.stdout or 'Application quit request failed').strip()
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # This process exited after the caller's observation.
        except OSError as exc:
            failures[pid] = str(exc) or type(exc).__name__
        if pid in windows_owners and pid in failures:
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

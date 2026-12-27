"""Shared fixtures for the `installer` tests: a fake source checkout, its `REPO_ROOT` patch, a Context, a recording
runner, and a copy of this checkout in its own repository for a test that runs the real installer."""
from __future__ import annotations

import atexit
from dataclasses import asdict
import inspect
import json
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Callable
import unittest
from unittest import mock

from git_hook_paths import git, hook_paths
from installer import cli, report
from installer.runner import ToolResult
from install_hooks import HookStatus

CHECKOUT = Path(__file__).resolve().parents[1]
_copy_template: Path | None = None


@contextmanager
def temporary_installer_home():
    """Pass a normal path to the shell but clean up even the deepest saved add-on on Windows."""
    from source_reference import io_path

    parent = Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(dir=io_path(parent, walk=True)) as home:
        yield str(parent / Path(home).name)


def retired_skill_receipt(root: Path, skill: Path, *, phase: str) -> Path:
    """Reproduce a clean Codex skill already moved by an installer that wrote work.json."""
    from retired_assets import content_identity

    group = root / 'deprecated-skill-backups' / ('a' * 32)
    group.mkdir(parents=True)
    backup = skill.rename(group / skill.name)
    info = backup.lstat()
    receipt = group / 'work.json'
    receipt.write_text(json.dumps(dict(schema_version=1, id=group.name, phase=phase, platform='codex',
        provider='core', kind='skill', ownership='ghost-alice-managed', source_path=str(skill),
        backup_path=str(backup), content_identity=content_identity(backup),
        entry_identity=[info.st_dev, info.st_ino], pending_id='retired-' + group.name)), encoding='utf-8')
    return receipt


def _installer_observation_run(native_run, *, watcher_home=None, child_pid=None):
    """Supply only the native observations shared by in-process and child installer fixtures."""
    def run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)):
            command = [str(arg) for arg in argv]
            if command[:3] == ['ps', '-ww', '-U'] and command[-2:] == ['-o', 'pid=,ppid=,comm=']:
                return subprocess.CompletedProcess(argv, 0, '1 0 fixture-idle\n', '')
            if (command[:4] == ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command']
                    and 'Get-CimInstance Win32_Process' in command[-1]):
                pid = child_pid
                if watcher_home is not None:
                    import json
                    ready = watcher_home / '.ghost-alice/adapters/aside-0.ready'
                    if ready.is_file() and not ready.is_symlink():
                        pid = json.loads(ready.read_bytes())['pid']
                if pid is not None:
                    if type(pid) is not int or pid <= 0:
                        raise ValueError('Invalid test child PID')
                    # Keep the native query and identity checks scoped to the fixture.
                    query = 'Get-CimInstance Win32_Process'
                    command[-1] = command[-1].replace(query, f'{query} -Filter "ProcessId = {pid}"')
                    result = native_run(command, *args, **kwargs)
                    if result.returncode or result.stdout.strip():
                        return result
                return subprocess.CompletedProcess(argv, 0,
                    '{"ProcessId":1,"ParentProcessId":0,"Name":"fixture-idle","ExecutablePath":"fixture-idle","CommandLine":"fixture-idle"}', '')
            if len(command) == 3 and command[:2] == ['launchctl', 'print']:
                target = command[2].split('/')
                if (len(target) == 3 and target[0] == 'gui' and target[1].isdigit()
                        and target[2] == 'org.ghost-alice.context-gateway'):
                    empty = '' if kwargs.get('text') or kwargs.get('encoding') else b''
                    return subprocess.CompletedProcess(argv, 113, empty, empty)
        return native_run(argv, *args, **kwargs)
    return run


# A long discovery run can outlive edits to this file. Keep the child fixture
# paired with the function the parent imported, before line offsets can change.
_OBSERVATION_SOURCE = inspect.getsource(_installer_observation_run)


def installer_observations(*, child_pid=None):
    """Patch native observations for an in-process installer test without replacing product decisions."""
    return mock.patch.object(subprocess, 'run', _installer_observation_run(subprocess.run, child_pid=child_pid))


def inject_installer_python(env: dict[str, str], extra: str = '', *, observe_watcher=False) -> None:
    """Apply the shared native observations to child Pythons and append any test-specific injection."""
    directory = Path(env['HOME']) / '.cache' / 'installer-python'
    directory.mkdir(parents=True, exist_ok=True)
    code = 'import os, subprocess\nfrom pathlib import Path\n' + _OBSERVATION_SOURCE
    watcher = "Path(os.environ['HOME'])" if observe_watcher else "None"
    code += f'\n_run = subprocess.run\nrun = _installer_observation_run(_run, watcher_home={watcher})\nsubprocess.run = run\n'
    (directory / 'sitecustomize.py').write_text(code + extra, encoding='utf-8')
    env['PYTHONPATH'] = str(directory)


def select_windows_installer_python(test: unittest.TestCase, env: dict[str, str], extra: str = '',
                                    *, observe_watcher=False) -> None:
    """Limit install.ps1 to the test interpreter and verify each installer invocation."""
    import sys

    def check_versions():
        versions = (Path(env['HOME']) / 'installer-python.txt').read_text().splitlines()
        test.assertEqual(set(versions), {f'{sys.version_info.major} {sys.version_info.minor}'})

    test.addCleanup(check_versions)
    paths = [p for p in env['PATH'].split(os.pathsep)
             if p and Path(p).name.lower() != 'windowsapps'
             and not (Path(p) / 'python.exe').is_file()
             and not list(Path(p).glob('python3*.exe'))]
    env['PATH'] = os.pathsep.join([str(Path(sys.executable).parent), *paths])
    for key in ('LOCALAPPDATA', 'APPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)'):
        env[key] = str(Path(env['HOME']) / key)
    inject_installer_python(env, """
import sys
if Path(sys.argv[0]).name == 'cli.py':
    with (Path(os.environ['HOME']) / 'installer-python.txt').open('a') as output:
        print(sys.version_info.major, sys.version_info.minor, file=output)
""" + extra, observe_watcher=observe_watcher)


def installer_env(home: str | Path) -> dict[str, str]:
    """Use fixture-owned home/config paths and the explicit Git checkout, without a host session identity."""
    home = Path(home)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GHOST_ALICE_", "GIT_"))
           and key not in {"CODEX_HOME", "CLAUDE_CONFIG_DIR", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID",
                           "CLAUDE_CODE_SESSION_ID"}}
    env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               GIT_CONFIG_GLOBAL=str(home / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1",
               CLAUDE_CONFIG_DIR=str(home / ".claude"),
               CODEX_HOME=str(home / ".codex"), GHOST_ALICE_INSTALL_PROGRESS="off", PYTHONDONTWRITEBYTECODE="1")
    inject_installer_python(env)
    return env


def run_pty(command: list[str], *, env: dict[str, str], cwd: Path,
            responses: list[tuple[str, str]] | None = None, timeout: float = 180) -> tuple[int, str]:
    """Run a real terminal child; optional `(prompt, answer)` pairs also attach terminal input.

    Each answer is sent only after its literal prompt appears. Without responses, stdin remains DEVNULL,
    as in the progress tests. A failed or timed-out child retains its compact installer log in the assertion.
    """
    if not hasattr(os, "openpty"):
        raise unittest.SkipTest("pseudo-terminal support is required")
    import select
    import signal

    env = env.copy()
    env.pop("GHOST_ALICE_INSTALL_PROGRESS", None)
    master_fd, slave_fd = os.openpty()
    proc = None
    output = bytearray()
    pending = list(responses or ())
    matched = 0
    search_from = 0
    deadline = time.monotonic() + timeout
    failure = None
    try:
        proc = subprocess.Popen(command, cwd=cwd, env=env,
                                stdin=slave_fd if responses is not None else subprocess.DEVNULL,
                                stdout=slave_fd, stderr=slave_fd, close_fds=True, start_new_session=True)
        os.close(slave_fd)
        slave_fd = -1
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = f"PTY child timed out after {timeout:g}s"
                break
            ready, _, _ = select.select([master_fd], [], [], min(0.1, remaining))
            if ready:
                try:
                    data = os.read(master_fd, 65536)
                except OSError as error:
                    import errno
                    if error.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    break
                output.extend(data)
                while matched < len(pending):
                    prompt, answer = pending[matched]
                    encoded = prompt.encode("utf-8")
                    found = output.find(encoded, search_from)
                    if found < 0:
                        break
                    os.write(master_fd, answer.encode("utf-8"))
                    search_from = found + len(encoded)
                    matched += 1
            elif proc.poll() is not None:
                break
        if failure is None:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                failure = f"PTY child timed out after {timeout:g}s"
        if failure is None and matched < len(pending):
            failure = f"PTY child ended before prompt: {pending[matched][0]!r}"
    finally:
        if proc is not None and (failure is not None or proc.poll() is None):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        if slave_fd != -1:
            os.close(slave_fd)
        os.close(master_fd)
    if failure is not None or proc.returncode:
        for log in sorted((Path(env["HOME"]) / ".ghost-alice" / "install").glob("*.log")):
            details = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
            output.extend(f"\nInstaller details ({log.name}):\n{details}\n".encode("utf-8"))
    text = output.decode("utf-8", errors="replace")
    if failure is not None:
        raise AssertionError(f"{failure}\n{text}")
    return proc.returncode, text


def destination_fixture(root: Path, **overrides) -> dict:
    """An explicit destination under `root`, with the locations a caller needs to vary."""
    value = dict(mode="isolated", owned_root=str(root), platform_dir=str(root / "platform"),
                 skills_dir=str(root / "skills"), ghost_root=str(root / "ghost"), ledger_root=str(root / "ledger"),
                 project_root=str(root / "project"), core_source_root=str(CHECKOUT))
    value.update(overrides)
    return value


def make_source(root: Path) -> Path:
    """A minimal checkout: `_shared`, skill `alpha`, family `fam/{one,two}`, catalog, platform bootstraps."""
    (root / "_shared").mkdir(parents=True)
    (root / "_shared" / "encoding_guard.py").write_text("", encoding="utf-8")
    (root / "_shared" / "install_hooks.py").write_text("", encoding="utf-8")
    (root / "alpha").mkdir()
    (root / "alpha" / "SKILL.md").write_text('---\nname: alpha\ndescription: "Alpha does one thing."\n---\n', encoding="utf-8")
    for sub in ("one", "two"):
        (root / "fam" / sub).mkdir(parents=True)
        (root / "fam" / sub / "SKILL.md").write_text(f"---\nname: {sub}\ndescription: {sub} skill\n---\n", encoding="utf-8")
    (root / "skill-catalog").mkdir()
    (root / "skill-catalog" / "skills.json").write_text("{}", encoding="utf-8")
    (root / "platforms" / "claude").mkdir(parents=True)
    (root / "platforms" / "claude" / "CLAUDE.md").write_text("# Ghost-ALICE Claude Bootstrap\n", encoding="utf-8")
    (root / "platforms" / "codex").mkdir(parents=True)
    (root / "platforms" / "codex" / "AGENTS.md").write_text("# Ghost-ALICE Codex Bootstrap\n", encoding="utf-8")
    (root / "platforms" / "codex" / "bootstrap.md").write_text("loader\n", encoding="utf-8")
    return root


# PowerShell keeps its own data, cache and config under HOME (XDG locations on Linux and macOS).
POWERSHELL_HOME_STATE = (".local", ".cache", ".config")


def installer_home_effects(home: Path) -> list[str]:
    """Entries under `home` other than PowerShell's own startup state: what an installer run left there."""
    return sorted(p.name for p in Path(home).iterdir() if p.name not in POWERSHELL_HOME_STATE)


def powershell_startup_paths(shell: list[str], home: Path, env: dict[str, str]) -> set[Path]:
    """Measure PowerShell's own Windows profile files before testing for installer side effects."""
    env.update(APPDATA=str(home / "AppData/Roaming"), LOCALAPPDATA=str(home / "AppData/Local"))
    subprocess.run([*shell, "-Command", "exit 0"], cwd=home, env=env, check=True, capture_output=True)
    return set(home.rglob("*"))


@contextmanager
def use_source(root: Path):
    """Run the installer from the fixture checkout `root`: patch `installer.runner.REPO_ROOT`,
    the one name of the checkout the installer runs from."""
    with mock.patch("installer.runner.REPO_ROOT", Path(root)), \
            mock.patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': os.environ.get('GIT_CEILING_DIRECTORIES') or str(Path(root).resolve().parent)}):
        yield


def make_context(home: Path, platform: str = "claude", **options) -> cli.Context:
    opts = cli.Options(platform=platform, **options)
    skills_dir = home / ".claude" / "skills" if platform == "claude" else home / ".agents" / "skills"
    return cli.Context(options=opts, platform=platform, skills_dir=skills_dir, addon_sources=list(opts.addon_sources))


def hook_status(platform='claude', action='install', status='installed'):
    """The child hook action's result, including the registration state."""
    details = {'action': action, 'items': [], 'errors': []}
    if action == 'uninstall':
        details['hooks_detached'] = status != 'error'
    return HookStatus(platform, f'HOOK_{status.upper()}', status, status, details)


class FakeRunner:
    """Records every `runner.run_tool` / `runner.run_command` call and answers with scripted results."""

    def __init__(self):
        self.calls: list[tuple[str, list[str], dict]] = []
        self.responses: list[tuple[Callable[[str, list[str]], bool], ToolResult | Callable]] = []

    def respond(self, matcher, result):
        """`matcher(script, args) -> bool`; `result` is a ToolResult or a callable returning one."""
        self.responses.append((matcher, result))

    def respond_to(self, script_suffix: str, result: ToolResult, *, arg: str | None = None):
        self.respond(lambda script, args: script.endswith(script_suffix) and (arg is None or arg in args), result)

    def _answer(self, script: str, args: list[str], kwargs: dict) -> ToolResult:
        for matcher, result in self.responses:
            if matcher(script, args):
                return result(script, args, kwargs) if callable(result) else result
        if script.endswith('install_hooks.py') and '--format' in args:
            platform = args[args.index('--platform') + 1]
            action = 'status' if '--status' in args else 'uninstall' if '--uninstall' in args else 'install'
            status = hook_status(platform, action, 'removed' if action == 'uninstall' else 'installed')
            return ToolResult(0, json.dumps({'returncode': 0, 'results': {platform: asdict(status)}}), '')
        return ToolResult(0, "" if kwargs.get("capture") else None, "" if kwargs.get("capture") else None)

    def run_tool(self, script, *args, **kwargs):
        args = [str(a) for a in args]
        self.calls.append((script, args, kwargs))
        return self._answer(script, args, kwargs)

    def run_command(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(("command", argv, kwargs))
        return self._answer("command", argv, kwargs)

    def tool_calls(self, script_suffix: str) -> list[list[str]]:
        return [args for script, args, _ in self.calls if script != "command" and script.endswith(script_suffix)]

    def commands(self) -> list[list[str]]:
        return [args for script, args, _ in self.calls if script == "command"]

    def patch(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(mock.patch("installer.runner.run_tool", self.run_tool))
        stack.enter_context(mock.patch("installer.runner.run_command", self.run_command))
        return stack


def quiet(home: Path, **kwargs) -> None:
    report.configure(verbose=kwargs.pop("verbose", False), report_child=kwargs.pop("report_child", False),
                     tty=False, progress_env="off", home=home, **kwargs)


def _template() -> Path:
    """This checkout's working tree as git sees it (tracked and untracked files that are not ignored), committed once
    in a new repository; made once per test process and removed when the process ends."""
    global _copy_template
    if _copy_template is None:
        root = tempfile.TemporaryDirectory(prefix="ghost-alice-checkout-")
        atexit.register(root.cleanup)
        template = Path(root.name) / "ghost-alice"
        template.mkdir()
        listing = git("-C", str(CHECKOUT), "ls-files", "-z", "--cached", "--others", "--exclude-standard", check=True)
        for name in filter(None, listing.stdout.split("\0")):
            source, copy = CHECKOUT / name, template / name
            if not (source.is_symlink() or source.is_file()):
                continue
            copy.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                copy.symlink_to(os.readlink(source))
            else:
                shutil.copy2(source, copy)
        # No background maintenance: it writes into .git while a test removes the copy.
        settings = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false")
        for args in (("init", "-q", "-b", "main"), ("config", "maintenance.auto", "false"), ("config", "gc.auto", "0"),
                     ("config", "user.name", "Ghost-ALICE tests"), ("config", "user.email", "tests@example.invalid"),
                     ("add", "-A"), ("commit", "-q", "-m", "Checkout copy for tests")):
            git("-C", str(template), *settings, *args, check=True)
        _copy_template = template
    return _copy_template


def checkout_copy(test: unittest.TestCase, *, parent: tempfile.TemporaryDirectory | None = None) -> Path:
    """A copy of this checkout in its own repository, for a test that runs the real installer from it; removed when
    the test ends. Supply a temporary parent to remove the checkout earlier with parent.cleanup().

    The install writes the git hook path of the repository it runs from and the full uninstall restores it, so a test
    that installs from this checkout would change the developer's repository and every worktree that inherits its
    configuration. The copy holds the working tree as it is now, committed once on `main`. When the test ends, it
    fails if the `core.hooksPath` values of this checkout changed (`git_hook_paths.hook_paths`)."""
    # The caller's CHECKOUT patch may end before its cleanup callbacks run.
    checkout = CHECKOUT
    before = hook_paths(checkout)
    # TemporaryDirectory handles read-only Git objects on Windows and reports cleanup failures.
    if parent is None:
        parent = tempfile.TemporaryDirectory(prefix="ghost-alice-source-")
    test.addCleanup(parent.cleanup)
    copy = Path(parent.name) / "ghost-alice"
    shutil.copytree(_template(), copy, symlinks=True)
    git("-C", str(copy), "remote", "add", "origin", str(_template()), check=True)

    def hook_paths_unchanged() -> None:
        after = hook_paths(checkout)
        if after != before:
            raise AssertionError(f"The test changed core.hooksPath of {checkout}: {before} -> {after}")

    test.addCleanup(hook_paths_unchanged)
    return copy.resolve()

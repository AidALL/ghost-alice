"""Isolated subprocess installer tests with a private native-service simulator.

The candidate gateway is a real loopback process. Only the launchctl executable
and explicitly selected failure boundaries are simulated. No user's native
service, configuration, credentials or installed files enter these fixtures.
The install record names the runtime the gateway runs from; the registration
command copies no module.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import content_digest  # noqa: E402
import context_gateway_install as gateway  # noqa: E402
import install_lock  # noqa: E402
import installed_payload  # noqa: E402
from context_gateway_model import GatewayBlocked, digest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
COMPANION = 'session-intent-analyzer/scripts/session_intent_ledger.py'

NATIVE = r'''
import json, os, pathlib, plistlib, signal, socket, subprocess, sys, time
root = pathlib.Path(os.environ['FAKE_NATIVE_ROOT'])
path = root / 'native.json'
state = json.loads(path.read_text()) if path.exists() else dict(active=False, boots=0, pids=[])
mode = os.environ.get('FAULT_CASE', '')
operation = sys.argv[1]
def save():
    path.write_text(json.dumps(state))
if operation == 'print':
    if mode == 'discovery-error':
        sys.exit(77)
    if not state['active']:
        sys.exit(113)
    if mode == 'malformed-discovery':
        print('service output cannot establish a definition')
    else:
        print('path = ' + (str(root / 'other.plist') if mode == 'different-agent' else state['agent']))
        print('pid = ' + str(state['pid']))
    sys.exit(0)
if operation == 'bootout':
    if mode == 'stop-error' or (mode == 'candidate-stop-error' and state['boots'] >= 2):
        sys.exit(5)
    try:
        os.kill(state['pid'], signal.SIGTERM)
    except ProcessLookupError:
        pass
    state['active'] = False
    save()
    for _ in range(100):
        with socket.socket() as probe:
            probe.settimeout(.05)
            if probe.connect_ex(('127.0.0.1', state['port'])):
                break
        time.sleep(.01)
    sys.exit(5 if mode == 'stop-after-kill-error' else 0)
if operation == 'bootstrap':
    state['boots'] += 1
    save()
    if mode == 'bootstrap-error' and state['boots'] == 2:
        sys.exit(5)
    agent = pathlib.Path(sys.argv[3])
    definition = plistlib.loads(agent.read_bytes())
    argv = definition['ProgramArguments']
    config = json.loads(pathlib.Path(argv[-1]).read_bytes())
    with open(definition['StandardErrorPath'], 'ab') as output:
        process = subprocess.Popen(argv, stdout=output, stderr=output, start_new_session=True)
    state.update(active=True, pid=process.pid, agent=str(agent), runtime=argv[2], port=config['port'])
    state['pids'].append(process.pid)
    save()
    if mode == 'unowned-state-content':
        pathlib.Path(argv[-1]).with_name('independent.txt').write_bytes(b'preserve independent user content')
    sys.exit(5 if mode == 'partial-bootstrap-error' and state['boots'] == 2 else 0)
sys.exit(64)
'''

DRIVER = r'''
import os, pathlib, sys
sys.path.insert(0, sys.argv.pop(1))
import context_gateway_install as gateway
gateway.sys.platform = 'darwin'
if not hasattr(os, 'getuid'):
    os.getuid = lambda: 1000
if os.name != 'posix' and '--dry-run' in sys.argv:
    # A preview queries launchctl but never runs the generated /bin/sh launcher.
    gateway._service_state = lambda domain: 'absent'
mode = os.environ.get('FAULT_CASE', '')
real_write, real_ready, real_record = gateway._write, gateway._ready, gateway._record
if mode in ('config-write-error', 'recovery-write-error'):
    hit = [False]
    def write(path, raw, permissions=0o600):
        real_write(path, raw, permissions)
        if path.name == 'config.toml' and (not hit[0] or mode == 'recovery-write-error'):
            hit[0] = True
            raise OSError('injected error after atomic replacement')
    gateway._write = write
if mode == 'record-write-error':
    def record(home, section):
        print('injecting OSError at service record write', file=sys.stderr)
        raise OSError('injected record write failure')
    gateway._record = record
if mode in ('readiness-error', 'candidate-stop-error', 'unowned-state-content'):
    calls = [0]
    def ready(state):
        calls[0] += 1
        return False if calls[0] == 1 else real_ready(state)
    gateway._ready = ready
sys.exit(gateway.main(sys.argv[1:]))
'''


@unittest.skipUnless(sys.version_info >= (3, 14), 'Subprocess gateway requires Python 3.14 with zstd')
class GatewayInstallerSubprocessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ghost-alice-isolated-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(self.stop_private_processes)
        self.home, self.runtime, self.codex, self.ledger, self.state = [self.root / n for n in
            ('home', 'home/.ghost-alice/runtime/current', 'home/.codex', 'ledger', 'gateway-state')]
        self.shared = self.runtime / '_shared'
        self.ghost = self.home / '.ghost-alice'
        self.agent = self.root / 'agent.plist'
        for path in (self.home, self.codex, self.ledger, self.root / 'bin'):
            path.mkdir(parents=True, exist_ok=True)
        shutil.copytree(ROOT / '_shared', self.shared,
                        ignore=shutil.ignore_patterns('__pycache__', 'test_*.py', '.pytest_cache'))
        (self.runtime / COMPANION).parent.mkdir(parents=True)
        shutil.copy2(ROOT / COMPANION, self.runtime / COMPANION)
        self.write_record()
        sqlite3.connect(self.ledger / 'ghost-state.sqlite3').close()
        (self.codex / 'config.toml').write_text('model="native"\n')
        (self.codex / 'config.toml').chmod(0o640)
        shim = self.root / 'bin/launchctl'
        shim.write_text('#!' + sys.executable + '\n' + NATIVE)
        shim.chmod(0o700)
        self.environment = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), PATH=str(shim.parent),
            FAKE_NATIVE_ROOT=str(self.root), FAULT_CASE='', PYTHONDONTWRITEBYTECODE='1')
        self.arguments = ['--codex-dir', str(self.codex), '--ledger-root', str(self.ledger),
            '--state-dir', str(self.state), '--launch-agent', str(self.agent)]

    def write_record(self, patches=None):
        """The install record the installer's runtime publish would have written, under this process's lock."""
        lock = self.ghost / 'install.lock'
        generation = install_lock.acquire_lock(lock, owner='installer:test:codex:test')
        try:
            if patches is None:
                entry = dict(kind='runtime', mode='copy', provider='core', source=str(ROOT / '_shared'),
                             source_commit='test', used_by=['codex'], installed_at='2026-10-20T00:00:00+00:00',
                             baseline='recorded')
                patches = {'targets': {
                    str(self.shared): dict(entry, name='_shared', files=content_digest.tree(self.shared)),
                    str(self.runtime / COMPANION): dict(entry, name=COMPANION,
                                                        files=content_digest.tree(self.runtime / COMPANION))}}
            installed_payload.update(self.ghost, patches)
        finally:
            install_lock.release_lock(lock, generation)

    def stop_private_processes(self):
        path = self.root / 'native.json'
        if path.exists():
            for pid in json.loads(path.read_text()).get('pids', []):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def run_cli(self, *, fault='', arguments=None):
        result = subprocess.run([sys.executable, '-B', '-c', DRIVER, str(ROOT / '_shared'),
            *(self.arguments if arguments is None else arguments)],
            env=dict(self.environment, FAULT_CASE=fault), capture_output=True, text=True, timeout=30)
        body = json.loads((result.stderr if result.returncode else result.stdout).strip().splitlines()[-1])
        print(json.dumps(dict(case=fault or body.get('status', body.get('action')), exit_code=result.returncode,
            error_code=body.get('error_code'), phase=body.get('phase'))), flush=True)
        return result, body

    @unittest.skipUnless(os.name == 'posix', 'private launchctl shim starts a /bin/sh gateway launcher')
    def seed(self):
        result, body = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(body['status'], 'installed')
        self.assertIsNotNone(self.service())
        return self.snapshot_owned()

    def service(self):
        return (installed_payload.read(self.ghost) or {}).get('service')

    def snapshot_owned(self):
        paths = [self.codex / 'config.toml', self.agent, self.state / 'state.json', installed_payload.path(self.ghost)]
        launcher = self.state / 'Ghost-ALICE Context Gateway'
        if launcher.exists():
            paths.append(launcher)
        return {p: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) for p in paths}

    def runtime_files(self):
        return {p: (p.read_bytes(), p.stat().st_ino) for p in self.runtime.rglob('*') if p.is_file()}

    def test_registration_copies_no_module_and_records_the_service(self):
        before = self.runtime_files()
        self.seed()
        self.assertEqual(self.runtime_files(), before)
        service = self.service()
        self.assertEqual((service['runtime_root'], service['program']), (str(self.runtime), str(self.shared / 'context_gateway.py')))
        self.assertTrue(service['listener_ready'])
        self.assertFalse((self.state / 'installation.json').exists())
        self.assertFalse((self.ghost / 'context-gateway-binding.json').exists())

    def test_live_binding_uses_startup_state_after_the_same_file_changes(self):
        from installer import gateway_participant
        import context_gateway_platform
        self.seed()
        state_path = self.state / 'state.json'
        contact = json.loads(state_path.read_bytes())
        native_before = (self.root / 'native.json').read_bytes()
        state_path.write_text(json.dumps(dict(contact, ledger_root=str(self.root / 'unrelated-ledger'))))
        with mock.patch.dict(os.environ, self.environment, clear=True):
            seen = gateway_participant.loaded_service(platform='darwin')
            binding = gateway_participant.listener_binding(seen, (self.ledger, self.ghost / 'session-intent'))
            self.assertEqual((binding.state, binding.ledger_root), ('related', self.ledger.resolve()))
            live = context_gateway_platform.listener_health(contact, inspect_binding=True)
            self.assertEqual(live['pid'], json.loads(native_before)['pid'])
            self.assertEqual(live['ledger_root'], str(self.ledger))
            with self.assertRaises(OSError):
                context_gateway_platform.listener_health(dict(contact, scope='wrong-scope'), inspect_binding=True)
            self.assertTrue(context_gateway_platform.ready(contact))
            selected, reason = gateway_participant.ledger_migration_participants(
                self.ghost, self.ledger, self.ghost / 'session-intent', platform='darwin')
            self.assertEqual(selected, [])
            self.assertTrue(reason, 'A changed disk file must not exempt the actual A writer')
            self.assertEqual(gateway_participant.ledger_migration_participants(
                self.ghost, self.root / 'other-a', self.ghost / 'other-b', platform='darwin'), ([], None))
        self.assertEqual((self.root / 'native.json').read_bytes(), native_before)

    def test_real_candidate_refresh_and_removal_keep_the_native_configuration_contract(self):
        original = self.seed()
        state = json.loads((self.state / 'state.json').read_bytes())
        result, _ = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        current = json.loads((self.state / 'state.json').read_bytes())
        self.assertEqual((current['port'], current['scope']), (state['port'], state['scope']))
        result, body = self.run_cli(arguments=['detach', '--user-home', str(self.home), '--apply'])
        self.assertEqual((result.returncode, body['action']), (0, 'detached'))
        self.assertEqual((self.codex / 'config.toml').read_text(), 'model="native"\n')
        self.assertFalse(self.agent.exists())
        self.assertFalse((self.state / 'Ghost-ALICE Context Gateway').exists())
        self.assertTrue((self.state / 'state.json').exists())
        self.assertIsNone(self.service())
        self.assertEqual(stat.S_IMODE((self.codex / 'config.toml').stat().st_mode), original[self.codex / 'config.toml'][1])

    def test_launcher_upgrade_restarts_the_existing_listener_with_its_original_python(self):
        self.seed()
        # Recreate the on-disk registration of a direct Python job.
        state_file = self.state / 'state.json'
        state = json.loads(state_file.read_bytes())
        del state['launcher_digest']
        state_file.write_text(json.dumps(state))
        plist = plistlib.loads(self.agent.read_bytes())
        launcher = Path(plist['ProgramArguments'][0])
        self.assertEqual(launcher, self.state / 'Ghost-ALICE Context Gateway')
        launcher.unlink()
        plist['ProgramArguments'][0] = sys.executable
        self.agent.write_bytes(plistlib.dumps(plist))
        self.write_record({'service': dict(self.service(), state_digest=digest(state_file.read_bytes()),
                                           launch_agent_digest=digest(self.agent.read_bytes()))})
        config = self.codex / 'config.toml'
        original = config.read_bytes(), config.stat().st_ino
        result, body = self.run_cli(arguments=['launcher', '--apply'])
        self.assertEqual((result.returncode, body.get('status')), (0, 'installed'), result.stderr)
        self.assertEqual((config.read_bytes(), config.stat().st_ino), original)
        self.assertEqual(Path(plistlib.loads(self.agent.read_bytes())['ProgramArguments'][0]), launcher)
        self.assertTrue(gateway.platform.ready(state))

    def selected_removal(self, names, *, remaining=True, fault=''):
        """Remove owned discovery copies while the gateway runs from its separate runtime."""
        from installer import cli, hosts, lifecycle
        from installer.runner import InstallerExit
        from installer_assets import write_ownership_marker
        from installer_testing import hook_status
        skills = self.home / '.agents/skills'
        for name in [*names, *(['task-router'] if remaining else []), '_shared']:
            target = skills / name
            shutil.copytree(ROOT / name, target,
                            ignore=shutil.ignore_patterns('__pycache__', 'test_*.py', '.pytest_cache'))
            write_ownership_marker(target, platform='codex', asset_id=name,
                source_repo=str(ROOT), source_commit='fixture', install_mode='copy')
        environment = dict(self.environment, FAULT_CASE=fault,
            PATH=self.environment['PATH'] + os.pathsep + os.environ.get('PATH', ''))
        ctx = cli.Context(options=cli.Options(platform='codex'), platform='codex', skills_dir=skills)
        lock = self.ghost / 'install.lock'
        generation = install_lock.acquire_lock(lock, owner='installer:test:codex:selected-removal')
        self.addCleanup(install_lock.release_lock, lock, generation)
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(gateway.sys, 'platform', 'darwin'), \
                mock.patch.object(hosts, 'install_hooks', return_value=hook_status('codex', 'uninstall', 'removed')), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return lifecycle.uninstall(ctx, ['--force', *names])
            except InstallerExit as stop:
                return stop.code

    def test_selected_discovery_removal_preserves_independent_gateway_runtime(self):
        self.seed()
        runtime, native, service = self.runtime_files(), (self.root / 'native.json').read_bytes(), self.service()
        code = self.selected_removal(['boundary-contract', 'session-intent-analyzer'], fault='stop-error')
        self.assertEqual(code, 0)
        skills = self.home / '.agents/skills'
        self.assertFalse((skills / 'boundary-contract').exists())
        self.assertFalse((skills / 'session-intent-analyzer').exists())
        self.assertTrue((skills / 'task-router/SKILL.md').is_file())
        self.assertTrue((skills / '_shared/context_gateway.py').is_file())
        self.assertEqual(self.runtime_files(), runtime)
        self.assertEqual((self.root / 'native.json').read_bytes(), native)
        self.assertEqual(self.service(), service)

    def test_last_discovery_removal_preserves_independent_gateway_runtime(self):
        self.seed()
        runtime, native, service = self.runtime_files(), (self.root / 'native.json').read_bytes(), self.service()
        code = self.selected_removal(['session-intent-analyzer'], remaining=False, fault='stop-error')
        self.assertEqual(code, 0)
        skills = self.home / '.agents/skills'
        self.assertFalse((skills / 'session-intent-analyzer').exists())
        self.assertFalse((skills / '_shared').exists())
        self.assertEqual(self.runtime_files(), runtime)
        self.assertEqual((self.root / 'native.json').read_bytes(), native)
        self.assertEqual(self.service(), service)

    def test_registered_gateway_does_not_account_for_an_unrecorded_management_command(self):
        self.seed()
        command = self.ghost / 'bin/ghost-alice'
        command.parent.mkdir(parents=True, exist_ok=True)
        command.write_text('user command')
        self.assertEqual(self.selected_removal(['session-intent-analyzer'], remaining=False), 1)
        self.assertEqual(command.read_text(), 'user command')

    def assert_private_service_detached(self):
        """Observe the native simulator, listener and artifacts, not just the guard result."""
        native = json.loads((self.root / 'native.json').read_text())
        self.assertFalse(native['active'])
        with socket.socket() as listener:
            listener.settimeout(.2)
            self.assertNotEqual(listener.connect_ex(('127.0.0.1', native['port'])), 0)
        self.assertFalse(self.agent.exists())
        self.assertEqual((self.codex / 'config.toml').read_text(), 'model="native"\n')
        self.assertIsNone(self.service())

    def full_removal_after_detach(self, fault):
        """Exercise one fault and its retry while full removal owns the service's runtime."""
        import install_destination
        import uninstall_cleanup as cleanup
        from installer_assets import write_ownership_marker
        from installer_testing import destination_fixture, installer_env

        target = self.home / '.agents/skills/task-router'
        target.mkdir(parents=True)
        (target / 'SKILL.md').write_text('owned discovery skill\n')
        write_ownership_marker(target, platform='codex', asset_id=target.name,
            source_repo=str(ROOT), source_commit='fixture', install_mode='copy')
        self.write_record({'targets': {str(target): dict(
            name=target.name, kind='skill', mode='copy', provider='core', source=str(ROOT / target.name),
            source_commit='fixture', used_by=['codex'], installed_at='2026-10-20T00:00:00+00:00',
            baseline='recorded', files=content_digest.tree(target))}})
        manifest = self.ghost / 'install-state/codex.json'
        manifest.parent.mkdir()
        manifest.write_text(json.dumps(dict(schema_version=1, platform='codex', source_root=str(ROOT),
            targets=[dict(target_name=target.name, dest_path=str(target), source_path=str(ROOT / target.name),
                          install_mode='copy')], system_env_changes=[])))
        snapshot = self.ghost / 'pending-merges/codex/snapshot.json'
        snapshot.parent.mkdir(parents=True)
        skill_path = str(target / 'SKILL.md')
        digest = content_digest.tree(target)['SKILL.md'].removeprefix('sha256:')
        snapshot.write_text(json.dumps(dict(version=2, platform='codex', files={skill_path: digest},
            file_records={skill_path: dict(path=skill_path, sha256=digest, asset_id=target.name,
                                          relative_path='task-router/SKILL.md')})))
        self.seed()
        original_files = {path.relative_to(target): path.read_bytes() for path in target.rglob('*') if path.is_file()}
        original_snapshot = snapshot.read_bytes()
        environment = installer_env(self.home)
        environment.update(FAKE_NATIVE_ROOT=str(self.root), FAULT_CASE='',
            PATH=self.environment['PATH'] + os.pathsep + os.environ.get('PATH', ''))
        report_path = self.root / 'full-uninstall-report.json'
        real_remove, real_write = cleanup._remove_path, installed_payload._write

        def remove(path):
            if fault == 'file-delete' and path == target:
                self.assert_private_service_detached()
                raise OSError('injected target deletion failure after service detach')
            return real_remove(path)

        def write(path, data):
            if fault == 'record-write' and path == installed_payload.path(self.ghost):
                previous = installed_payload.read(self.ghost) or {}
                proposed = json.loads(data)
                if str(target) in previous.get('targets', {}) and str(target) not in proposed.get('targets', {}):
                    self.assert_private_service_detached()
                    self.assertFalse(target.exists())
                    raise OSError('injected target record write failure after service detach')
            return real_write(path, data)

        def run(*, inject):
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
                stack.enter_context(install_destination.use(destination_fixture(self.root,
                    platform_dir=str(self.codex), skills_dir=str(target.parent),
                    ghost_root=str(self.ghost), ledger_root=str(self.ledger))))
                stack.enter_context(mock.patch.object(gateway.sys, 'platform', 'darwin'))
                lock = self.ghost / 'install.lock'
                generation = install_lock.acquire_lock(lock, owner='installer:test:codex:full-removal')
                stack.callback(install_lock.release_lock, lock, generation)
                if inject:
                    stack.enter_context(mock.patch.object(cleanup, '_remove_path', side_effect=remove))
                    stack.enter_context(mock.patch.object(installed_payload, '_write', side_effect=write))
                output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                code = cleanup.main(['--platform', 'codex', '--install-state-manifest', str(manifest),
                                     '--report-path', str(report_path), '--apply'])
            return code, json.loads(report_path.read_text()), output.getvalue()

        code, report, output = run(inject=True)
        self.assert_private_service_detached()
        self.assertNotEqual(code, 0, report)
        self.assertTrue(report['partial'])
        self.assertIn('partial:', output)
        self.assertTrue(any(item.get('kind') == 'context-gateway' and item.get('action') == 'detached'
                            for item in report['items']))
        item = next(item for item in report['items'] if item.get('kind') == 'install-target'
                    and item.get('path') == str(target))
        self.assertEqual(item['action'], 'manual-review')
        self.assertEqual(item['file_state'], 'present' if fault == 'file-delete' else 'absent')
        self.assertIn('injected target', '\n'.join(item.get('errors', [])))
        self.assertTrue(manifest.is_file())
        self.assertTrue(snapshot.is_file())
        self.assertIn(str(target), installed_payload.read(self.ghost)['targets'])
        self.assertEqual([row['dest_path'] for row in json.loads(manifest.read_text())['targets']], [str(target)])
        if fault == 'file-delete':
            self.assertEqual({path.relative_to(target): path.read_bytes()
                              for path in target.rglob('*') if path.is_file()}, original_files)
            self.assertEqual(snapshot.read_bytes(), original_snapshot)
        else:
            self.assertFalse(target.exists())
            pruned = json.loads(snapshot.read_text())
            self.assertNotIn(skill_path, pruned['files'])
            self.assertNotIn(skill_path, pruned['file_records'])
        detached_native = (self.root / 'native.json').read_bytes()
        code, report, _ = run(inject=False)
        self.assertEqual(code, 0, report)
        self.assertFalse(report['partial'], report)
        for path in (target, self.ghost / 'runtime', manifest, snapshot, installed_payload.path(self.ghost)):
            self.assertFalse(path.exists(), str(path))
        self.assert_private_service_detached()
        self.assertEqual((self.root / 'native.json').read_bytes(), detached_native)

    def test_full_removal_file_error_keeps_real_service_detached_and_retry_finishes(self):
        self.full_removal_after_detach('file-delete')

    def test_full_removal_record_error_keeps_real_service_detached_and_retry_finishes(self):
        self.full_removal_after_detach('record-write')

    def test_dry_run_prints_a_plan_and_exits_without_applying_it(self):
        original = (self.codex / 'config.toml').read_bytes()
        record = installed_payload.path(self.ghost).read_bytes()
        result, body = self.run_cli(arguments=[*self.arguments, '--dry-run'])
        self.assertEqual((result.returncode, body['status']), (0, 'dry-run'))
        self.assertTrue(body['changes'])
        plan = body['plan']
        self.assertEqual(plan['service_before'], 'absent')
        self.assertEqual([step['phase'] for step in plan['steps']],
            ['prepare', 'verify-absence', 'stage', 'bootstrap', 'readiness', 'commit', 'retire'])
        self.assertTrue(plan['preconditions'])
        self.assertTrue(plan['steps'][0]['files'])
        self.assertIn('preserved', plan)
        self.assertTrue(plan['recovery'])
        self.assertFalse(self.state.exists())
        self.assertFalse(self.agent.exists())
        self.assertEqual((self.codex / 'config.toml').read_bytes(), original)
        self.assertEqual(installed_payload.path(self.ghost).read_bytes(), record)
        self.assertFalse((self.root / 'native.json').exists())

    def test_detach_preview_returns_service_file_preservation_and_recovery_plan(self):
        original = self.seed()
        result, body = self.run_cli(arguments=['detach', '--user-home', str(self.home)])
        self.assertEqual((result.returncode, body['status'], body['action']), (0, 'dry-run', 'would-detach'))
        plan = body['plan']
        self.assertEqual(plan['service_before'], 'running')
        self.assertEqual([step['phase'] for step in plan['steps']],
            ['prepare', 'stop', 'verify-absence', 'stage', 'commit', 'retire'])
        self.assertIn(str(self.state), plan['preserved'])
        self.assertEqual(self.snapshot_owned(), original)
        self.assertTrue(json.loads((self.root / 'native.json').read_text())['active'])

    def test_unknown_native_discovery_and_wrong_loaded_agent_exit_3_before_replacement(self):
        original = self.seed()
        for fault in ('discovery-error', 'malformed-discovery', 'different-agent', 'stop-error', 'stop-after-kill-error'):
            with self.subTest(fault=fault):
                # Each failure is independent; restart a certified stopped prior
                # service before exercising the next failure condition.
                native = json.loads((self.root / 'native.json').read_text())
                if not native['active']:
                    result, _ = self.run_cli()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    original = self.snapshot_owned()
                result, body = self.run_cli(fault=fault)
                self.assertEqual((result.returncode, body['error_code']), (3, 'GATEWAY_SERVICE_UNCONFIRMED'))
                self.assertEqual(self.snapshot_owned(), original)

    def test_partial_start_writes_and_readiness_errors_restore_and_exit_4(self):
        self.seed()
        for fault in ('bootstrap-error', 'partial-bootstrap-error', 'readiness-error', 'config-write-error',
                      'record-write-error'):
            with self.subTest(fault=fault):
                # Native fault counts select the first candidate after the seed.
                native_path = self.root / 'native.json'
                native = json.loads(native_path.read_text()); native['boots'] = 1
                native_path.write_text(json.dumps(native))
                original = self.snapshot_owned()
                result, body = self.run_cli(fault=fault)
                self.assertEqual((result.returncode, body['error_code']), (4, 'GATEWAY_OPERATION_RESTORED'), result.stderr)
                if fault == 'record-write-error':
                    self.assertIn('injecting OSError at service record write', result.stderr)
                self.assertEqual(self.snapshot_owned(), original)
                self.assertTrue(json.loads(native_path.read_text())['active'])

    def test_uncertain_candidate_shutdown_preserves_candidate_and_exits_5(self):
        self.seed()
        result, body = self.run_cli(fault='candidate-stop-error')
        self.assertEqual((result.returncode, body['error_code']), (5, 'GATEWAY_RECOVERY_UNCONFIRMED'))
        self.assertTrue(json.loads((self.root / 'native.json').read_text())['active'])
        self.assertTrue(list((self.state / 'backups').glob('*-artifacts/manifest.json')))

    @unittest.skipUnless(os.name == 'posix', 'private launchctl shim starts a /bin/sh gateway launcher')
    def test_failed_recovery_and_independent_first_install_content_are_preserved(self):
        result, body = self.run_cli(fault='unowned-state-content')
        self.assertEqual((result.returncode, body['error_code']), (5, 'GATEWAY_RECOVERY_UNCONFIRMED'))
        self.assertEqual((self.state / 'independent.txt').read_bytes(), b'preserve independent user content')

    def test_write_failure_during_recovery_reports_uncertainty(self):
        self.seed()
        result, body = self.run_cli(fault='recovery-write-error')
        self.assertEqual((result.returncode, body['error_code']), (5, 'GATEWAY_RECOVERY_UNCONFIRMED'))
        self.assertFalse(json.loads((self.root / 'native.json').read_text())['active'])

    def test_a_loaded_service_without_a_record_entry_is_preserved_and_its_program_removal_is_held(self):
        from installer import gateway_participant
        self.seed()
        self.write_record({'service': None})
        native = (self.root / 'native.json').read_bytes()

        def removal(removing, fault=''):
            environment = dict(self.environment, FAULT_CASE=fault)
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(gateway.sys, 'platform', 'darwin'):
                return gateway_participant.removal(self.ghost, removing, remove_codex=False, apply_changes=True)

        result = removal([self.root / 'independent-claude'])
        self.assertEqual(result['action'], 'unchanged')
        with self.assertRaises(GatewayBlocked) as held:
            removal([self.shared])
        self.assertEqual((held.exception.exit_code, held.exception.code), (3, 'GATEWAY_SERVICE_UNCONFIRMED'))
        with self.assertRaises(GatewayBlocked) as held:
            removal([self.root / 'independent-claude'], fault='discovery-error')
        self.assertEqual((held.exception.exit_code, held.exception.code), (3, 'GATEWAY_SERVICE_UNCONFIRMED'))
        self.assertEqual((self.root / 'native.json').read_bytes(), native)
        self.assertTrue(self.agent.exists())

    def test_changed_launch_agent_blocks_before_any_service_stop_and_exits_2(self):
        self.seed()
        self.agent.write_bytes(self.agent.read_bytes() + b'\n')
        original, native = self.snapshot_owned(), (self.root / 'native.json').read_bytes()
        result, body = self.run_cli()
        self.assertEqual((result.returncode, body['error_code']), (2, 'GATEWAY_PRECONDITION'))
        self.assertEqual(self.snapshot_owned(), original)
        self.assertEqual((self.root / 'native.json').read_bytes(), native)

    def test_registration_without_a_runtime_target_exits_2(self):
        self.write_record({'targets': {}})
        record = json.loads(installed_payload.path(self.ghost).read_text())
        record['targets'] = {}
        installed_payload.path(self.ghost).write_text(json.dumps(record))
        result, body = self.run_cli()
        self.assertEqual((result.returncode, body['error_code']), (2, 'GATEWAY_PRECONDITION'))
        self.assertIn('Install Core first', body['detail'])
        self.assertFalse(self.agent.exists())
        self.assertFalse((self.root / 'native.json').exists())


if __name__ == '__main__':
    unittest.main()

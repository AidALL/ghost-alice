"""Check adapter boundaries, Aside profile sync, watcher recovery and login registration."""
from __future__ import annotations

import ast
from contextlib import closing
import errno
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SHARED = Path(__file__).resolve().parent
ROOT = SHARED.parent
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import install_lock  # noqa: E402
import install_transaction  # noqa: E402
import installed_payload  # noqa: E402
import ledger_access  # noqa: E402
from symlink_testing import fixture_symlink  # noqa: E402
from installer import participant  # noqa: E402
from installer_testing import installer_observations  # noqa: E402
from test_hook_definitions import GATEWAY_MODULES, RUNTIME_MODULES, _imported_modules  # noqa: E402


OWNED_PRODUCTION_FILES = (
    SHARED / "installer" / "adapter_model.py",
    SHARED / "installer" / "adapter_inventory.py",
    SHARED / "installer" / "adapter_plan.py",
    SHARED / "installer" / "adapter_platform.py",
    SHARED / "installer" / "adapter_transaction.py",
    SHARED / "installer" / "adapter_install.py",
    SHARED / "installer" / "aside_participant.py",
    SHARED / "installer" / "participants.py",
    SHARED / "installer" / "lock.py",
    SHARED / "installer" / "aside_login.py",
    SHARED / "installer" / "adapters.py",
    ROOT / "scripts" / "project_adapters.py",
    ROOT / "platforms" / "aside" / "sync.py",
)

ASIDE_SCHEMA = """
    CREATE TABLE projects(id TEXT PRIMARY KEY, workspace_path TEXT NOT NULL);
    CREATE TABLE sessions(id TEXT PRIMARY KEY, project_id TEXT, cwd TEXT NOT NULL, trigger TEXT,
        parent_id TEXT, branched_from TEXT, detached_from_project INTEGER DEFAULT 0,
        incognito INTEGER DEFAULT 0, ephemeral INTEGER DEFAULT 0, routine_id TEXT, channel_route_key TEXT,
        created_at INTEGER NOT NULL DEFAULT (unixepoch()));
    CREATE TABLE session_turns(id INTEGER PRIMARY KEY, session_id TEXT, turn_id TEXT, user_message TEXT,
        final_assistant_message TEXT, finished_at INTEGER, aborted_at INTEGER,
        resume_attempts INTEGER DEFAULT 0, steering_messages TEXT DEFAULT '[]');
"""
USER_TASKS = '{"type":"user","source":"tasks-page"}'
USER_NEWTAB = '{"type":"user","source":"new-tab"}'
PROMPT_JSON = '[{"role":"user","content":"private prompt body"}]'
REPLY_JSON = '[{"role":"assistant","responseId":"resp-1","stopReason":"stop","content":[{"type":"text","text":"final answer"}]}]'


class FakeAsideEffects:
    """In-memory deterministic Aside watcher effects for participant & recovery testing."""

    def __init__(self, *, running: bool = True, fail_stop: bool = False, fail_ready: bool = False):
        self.running = running
        self.fail_stop = fail_stop
        self.fail_ready = fail_ready
        self.calls: list[str] = []
        self.next_pid = 41000

    def observe_running(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        self.calls.append(f"observe:{profile}:{self.running}")
        return self.running

    def active_lifetime(self, lifetime_file: Path, token: str) -> bool:
        return self.running

    def stop(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        self.calls.append(f"stop:{profile}")
        if not self.fail_stop:
            self.running = False
        return not self.running

    def write_lifetime(self, lifetime_file: Path, token: str) -> None:
        self.calls.append(f"write_lifetime:{lifetime_file.name}")

    def start(self, home: Path, profile: str, token: str, script: Path, lifetime_file: Path,
              python_executable: str | None = None) -> int:
        self.calls.append(f"start:{profile}")
        self.running = True
        self.next_pid += 1
        return self.next_pid

    def confirm_ready(self, home: Path, profile: str, pid: int, script: Path,
                      lifetime_file: Path, token: str) -> bool:
        self.calls.append(f"ready:{profile}:{pid}")
        return not self.fail_ready

    def enable_writes(self, ghost_root: Path, profile: str, lifetime_file: Path, token: str) -> None:
        self.calls.append(f"write_enabled:{profile}:{ghost_root.name}")


class ArchitectureAndPurityTests(unittest.TestCase):
    def test_six_srp_modules_and_participants_exist_with_zero_regex_imports(self):
        for path in OWNED_PRODUCTION_FILES:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertTrue(path.is_file(), f"Missing required module: {path}")
                imported = {mod for mod, _ in _imported_modules(path)}
                self.assertNotIn("re", imported, f"{path} must not import re")

    def test_adapter_plan_is_pure_with_no_io_or_subprocess(self):
        plan_path = SHARED / "installer" / "adapter_plan.py"
        self.assertTrue(plan_path.is_file())
        imported = {mod for mod, _ in _imported_modules(plan_path)}
        forbidden = {"subprocess", "shutil", "tempfile", "atomic_write", "os", "scripts"}
        self.assertEqual(imported & forbidden, set(), f"Impure imports in adapter_plan.py: {imported & forbidden}")
        tree = ast.parse(plan_path.read_text(encoding="utf-8"))
        forbidden_attrs = {"write_bytes", "write_text", "unlink", "mkdir", "rmdir", "chmod", "replace", "rename"}
        found_attrs: list[str] = []
        found_open: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
                found_attrs.append(f"{node.lineno}:{node.attr}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                found_open.append(node.lineno)
        self.assertEqual(found_attrs, [], f"Impure attribute access in adapter_plan.py: {found_attrs}")
        self.assertEqual(found_open, [], f"open() call in adapter_plan.py: {found_open}")

    def test_installer_never_imports_scripts_or_runtime_or_shadows_stdlib(self):
        installer_files = sorted((SHARED / "installer").glob("*.py"))
        for path in installer_files:
            with self.subTest(module=path.name):
                imported = {mod for mod, _ in _imported_modules(path)}
                self.assertNotIn("scripts", imported, f"{path.name} must not import scripts")
                self.assertEqual(imported & set(RUNTIME_MODULES), set(),
                                 f"{path.name} imports runtime module: {imported & set(RUNTIME_MODULES)}")
                if path.stem != "gateway_participant":
                    self.assertEqual(imported & set(GATEWAY_MODULES), set(),
                                     f"{path.name} must not import gateway modules")
        names = {path.stem for path in installer_files} - {"__init__"}
        self.assertEqual(sorted(names & set(sys.stdlib_module_names)), [])

    def test_aside_instructions_use_isolated_utf8_flags_and_no_core_paraphrase(self):
        from installer import adapter_plan
        text = adapter_plan.instructions("aside:0").decode("utf-8")
        self.assertIn("~/.ghost-alice/adapters/common-governance.md", text)
        self.assertIn("-I -B -X utf8", text)
        self.assertNotIn("python -B ", text)
        agents_md = (ROOT / "platforms" / "aside" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("-I -B -X utf8", agents_md)
        self.assertNotIn("python -B ", agents_md)
        self.assertNotIn("approval was granted", agents_md)


class AsideParticipantAndCompositeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.adapters = self.ghost / "adapters"
        self.script = self.adapters / "bin" / "aside_sync.py"
        self.lifetime = self.adapters / "aside-0.enabled"
        self.login_file = self.home / "Library" / "LaunchAgents" / "org.ghost-alice.aside.0.plist"
        self.registration = {
            "profile": "0",
            "token": "tok0",
            "home": str(self.home),
            "adapters_root": str(self.adapters),
            "runtime_root": str(self.ghost / "runtime" / "current"),
            "script": str(self.script),
            "lifetime_file": str(self.lifetime),
            "login_file": str(self.login_file),
            "launcher": str(self.adapters / "bin" / "Ghost-ALICE Aside 0"),
            "manifest_path": str(self.adapters / "manifest.json"),
            "config_path": str(self.ghost / "config.json"),
        }

    def test_repair_keeps_an_active_registration_but_never_revives_a_missing_marker(self):
        from installer import adapter_install, adapter_platform, aside_participant
        from installer.adapter_model import READER
        from installer_testing import installer_env

        db = self.home / ".aside/u/0/state.db"
        db.parent.mkdir(parents=True)
        db.touch()
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))
        self.enterContext(mock.patch.object(adapter_install, "_runtime_files", return_value={
            READER: b"reader", ".ghost-alice/adapters/common-governance.md": b"common",
        }))
        self.enterContext(mock.patch.object(adapter_platform, "check_profile"))
        observed = self.enterContext(mock.patch.object(aside_participant.DefaultAsideWatcherEffects, "_pids"))

        def launch(home, profile, token, **kwargs):
            self.assertEqual(self.lifetime.read_text(), "pending:" + token)
            self.lifetime.with_suffix(".ready").write_text(json.dumps(dict(
                pid=311, lifetime_id=token, ledger_root=str(self.ghost / "session-intent"), generation=None)))
            return 311

        start = self.enterContext(mock.patch.object(adapter_platform, "start_watcher", side_effect=launch))
        adapter_install.sync("install", home=self.home, platform="darwin")
        original = self.lifetime.read_text()
        observed.side_effect = [[310], [], [], [311], [311]]
        adapter_install.sync("repair", home=self.home, platform="darwin", start=True)
        self.assertEqual(self.lifetime.read_text(), original)

        # A failed start on a stopped but registered profile must restore its active marker.
        observed.side_effect = [[], []]
        start.side_effect = OSError("launch interrupted")
        with self.assertRaises(aside_participant.AsideFailure):
            adapter_install.sync("repair", home=self.home, platform="darwin", start=True)
        self.assertEqual(self.lifetime.read_text(), original)

        self.lifetime.unlink()
        observed.side_effect = [[], [311], [311]]
        start.side_effect = launch
        adapter_install.sync("repair", home=self.home, platform="darwin", start=True)
        self.assertNotEqual(self.lifetime.read_text(), original)

    def test_darwin_argv_einval_requires_a_verified_zombie_or_vanished_pid(self):
        from installer import aside_participant, hosts

        candidate = subprocess.CompletedProcess([], 0, "311 python aside_sync.py --watch-profile", "")
        for result, exited in ((("311 Z+", 0), True), (("311 S", 0), False),
                               (("312 Z", 0), False), (("311 Z", 1), False), (("", 1), False)):
            output, status = result
            query = subprocess.CompletedProcess([], status, output, "")
            with self.subTest(result=result), mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(os, "getuid", return_value=101, create=True), \
                    mock.patch.object(os, "kill", return_value=None), \
                    mock.patch.object(subprocess, "run", side_effect=[candidate, query]), \
                    mock.patch.object(hosts, "_process_argv", side_effect=OSError(errno.EINVAL, "exited")):
                if exited:
                    self.assertEqual(aside_participant._posix_watcher_pids("0", self.lifetime, self.script), [])
                else:
                    with self.assertRaises(aside_participant.AsideServiceError):
                        aside_participant._posix_watcher_pids("0", self.lifetime, self.script)

    def test_unlinked_lifetime_does_not_authorize_restart_or_rollback_of_a_live_pid(self):
        from installer import aside_participant

        self.adapters.mkdir()
        for when in ("before-observation", "after-checkpoint"):
            with self.subTest(when=when):
                if when == "after-checkpoint":
                    self.lifetime.write_text("tok0", encoding="utf-8")
                checkpoints = []

                def save(key, data):
                    checkpoints.append(data)
                    if when == "after-checkpoint" and len(checkpoints) == 1:
                        self.lifetime.unlink()

                ctx = participant.PublishContext(self.ghost, "adapters", "test", (self.script,), save)
                part = aside_participant.AsideWatcherParticipant(self.ghost, self.registration)
                with mock.patch.object(part.effects, "_pids", side_effect=[[311], [], []]), \
                        mock.patch.object(part.effects, "start") as launch:
                    part.before_publish(ctx)
                    self.assertFalse(checkpoints[-1]["was_running"])
                    if when == "before-observation":
                        self.assertFalse(checkpoints[0]["was_running"])
                    part.after_publish(ctx)
                    part.after_restore(ctx)
                    launch.assert_not_called()
                self.assertFalse(self.lifetime.exists())

    def test_aside_participant_lifecycle_affects_and_staged_start(self):
        from installer import aside_participant
        effects = FakeAsideEffects(running=True)
        part = aside_participant.AsideWatcherParticipant(
            self.ghost, self.registration, effects=effects, platform="darwin"
        )
        self.assertIsInstance(part, participant.Participant)
        self.assertTrue(aside_participant.affects(self.registration, (self.script,)))
        self.assertTrue(aside_participant.affects(self.registration, (self.ghost / "config.json",)))
        self.assertTrue(aside_participant.affects(self.registration, (self.login_file,)))
        self.assertFalse(aside_participant.affects(self.registration, (self.home / "unrelated.txt",)))

        checkpoints: dict[str, dict] = {}
        ctx = participant.PublishContext(
            ghost_root=self.ghost,
            host="adapters",
            txid="tx-aside-1",
            destinations=(self.script,),
            checkpoint=lambda key, value: checkpoints.__setitem__(key, dict(value)),
        )
        part.before_publish(ctx)
        self.assertIn("aside:0", checkpoints)
        self.assertTrue(checkpoints["aside:0"]["was_running"])
        self.assertFalse(effects.running)
        self.assertEqual(part.stage, aside_participant.STAGE_STOPPED)

        part.after_publish(ctx)
        self.assertTrue(effects.running)
        self.assertEqual(part.stage, aside_participant.STAGE_READY)
        self.assertFalse(any(c.startswith("write_enabled:") for c in effects.calls))
        part.enable_writes()
        self.assertEqual(part.stage, aside_participant.STAGE_WRITE_ENABLED)
        self.assertEqual(
            [c for c in effects.calls if c.startswith(("start:", "ready:", "write_enabled:"))],
            ["start:0", "ready:0:41001", "write_enabled:0:.ghost-alice"],
        )

    def test_aside_participant_pauses_at_ready_under_active_migration_barrier_then_enables_writes(self):
        from installer import aside_participant
        custom_ghost = self.home / "custom-ghost-root"
        custom_ghost.mkdir()
        ledger_access.write_migration_barrier(
            custom_ghost,
            source_root=self.home / "ledger-a",
            destination_root=self.home / "ledger-b",
            generation="gen-step7",
            participants=["aside:0"],
        )
        effects = FakeAsideEffects(running=True)
        part = aside_participant.AsideWatcherParticipant(
            custom_ghost, self.registration, effects=effects, platform="darwin"
        )
        checkpoints: dict[str, dict] = {}
        ctx = participant.PublishContext(
            ghost_root=custom_ghost,
            host="adapters",
            txid="tx-step7",
            destinations=(self.script,),
            checkpoint=lambda key, value: checkpoints.__setitem__(key, dict(value)),
        )
        part.before_publish(ctx)
        # Step 7: barrier active -> after_publish advances to STAGE_READY without enabling writes.
        part.after_publish(ctx)
        self.assertEqual(part.stage, aside_participant.STAGE_READY)
        self.assertEqual(checkpoints["aside:0"]["stage"], aside_participant.STAGE_READY)
        self.assertFalse(any(c.startswith("write_enabled:") for c in effects.calls))

        # DefaultAsideWatcherEffects.enable_writes checks custom_ghost (NOT home/.ghost-alice) and blocks while active.
        real_effects = aside_participant.DefaultAsideWatcherEffects()
        with self.assertRaises(aside_participant.AsideServiceError):
            real_effects.enable_writes(custom_ghost, "0", self.lifetime, "tok0")

        # A cleared barrier alone cannot authorize a reader with no readiness acknowledgement.
        ledger_access.clear_migration_barrier(custom_ghost, generation="gen-step7")
        with self.assertRaises(aside_participant.AsideServiceError):
            real_effects.enable_writes(custom_ghost, "0", self.lifetime, "tok0")
        part.enable_writes()
        self.assertEqual(part.stage, aside_participant.STAGE_WRITE_ENABLED)
        self.assertIn(f"write_enabled:0:{custom_ghost.name}", effects.calls)

    def test_aside_participant_restore_preserves_stopped_state(self):
        from installer import aside_participant
        effects = FakeAsideEffects(running=False)
        part = aside_participant.AsideWatcherParticipant(
            self.ghost, self.registration, effects=effects, platform="darwin"
        )
        checkpoints: dict[str, dict] = {}
        ctx = participant.PublishContext(
            ghost_root=self.ghost,
            host="adapters",
            txid="tx-aside-2",
            destinations=(self.script,),
            checkpoint=lambda key, value: checkpoints.__setitem__(key, dict(value)),
        )
        part.before_publish(ctx)
        self.assertFalse(checkpoints["aside:0"]["was_running"])
        part.before_restore(ctx)
        part.after_restore(ctx)
        self.assertFalse(effects.running)
        self.assertFalse(any(c.startswith("start:") for c in effects.calls))

    def test_composite_recovery_reconstructs_gateway_and_aside_together(self):
        from installer import aside_participant, gateway_participant, lock, participants
        gw_runtime = self.ghost / "runtime" / "current"
        gw_service = {
            "runtime_root": str(gw_runtime),
            "program": str(gw_runtime / "_shared" / "context_gateway.py"),
            "launch_agent": str(self.home / "Library" / "LaunchAgents" / "org.ghost-alice.context-gateway.plist"),
            "state_path": str(self.ghost / "context-gateway" / "state.json"),
            "config_path": str(self.home / ".codex" / "config.toml"),
            "state_digest": "a" * 64,
        }
        original_record = {"service": gw_service}
        states = {
            "gateway": {"service": dict(gw_service), "was_running": True},
            "aside:0": {
                "profile": "0",
                "registration": dict(self.registration),
                "was_running": True,
                "token": "tok0",
                "stage": aside_participant.STAGE_STOPPED,
            },
        }
        ctx = participant.PublishContext(
            ghost_root=self.ghost,
            host="installer",
            txid="tx-composite",
            destinations=(gw_runtime / "_shared", self.script),
        )
        registered = aside_participant.AsideWatcherParticipant(self.ghost, self.registration, platform="darwin")
        with mock.patch.object(aside_participant, "participants", return_value=[registered]):
            reconstructed = participants.recovery_participants(ctx, states, original_record)
        self.assertEqual(len(reconstructed), 2)
        self.assertIsInstance(reconstructed[0], gateway_participant.GatewayParticipant)
        self.assertIsInstance(reconstructed[1], aside_participant.AsideWatcherParticipant)
        self.assertTrue(reconstructed[0].recovering)
        self.assertTrue(reconstructed[1].recovering)
        self.assertEqual(reconstructed[1].profile, "0")

        # Verify lock.py wires participants.recovery_participants into install_transaction.recover.
        with mock.patch.object(install_transaction, "unfinished", return_value=["tx-composite"]), \
             mock.patch.object(install_transaction, "recover", return_value=[]) as recover_mock:
            lock.restore_unfinished_publishes(self.ghost)
        self.assertIs(recover_mock.call_args.kwargs["participant_factory"], participants.recovery_participants)

    def test_end_to_end_recover_resumes_aside_participant_with_checkpoints(self):
        from installer import aside_participant, participants

        lock_gen = install_lock.acquire_lock(self.ghost / "install.lock", owner="installer:test:adapters:1")
        self.addCleanup(install_lock.release_lock, self.ghost / "install.lock", lock_gen)

        # Create an interrupted journal containing an aside:0 checkpoint.
        self.script.parent.mkdir(parents=True, exist_ok=True)
        self.script.write_text("# original\n", encoding="utf-8")
        journal = install_transaction.Journal.begin(
            {"ghost_root": str(self.ghost), "host": "adapters"},
            [{"name": "aside_sync", "kind": "runtime", "dest": str(self.script), "mode": "copy"}],
        )
        journal.checkpoint(
            "aside:0",
            {
                "profile": "0",
                "registration": dict(self.registration),
                "was_running": True,
                "token": "tok0",
                "stage": aside_participant.STAGE_STOPPED,
            },
        )
        # Simulate crash after before_restore completed once: re-running recover must resume cleanly.
        effects = FakeAsideEffects(running=False)
        factory = lambda ctx, states, orig: participants.recovery_participants(
            ctx, states, orig, aside_effects=effects, platform="darwin"
        )
        registered = aside_participant.AsideWatcherParticipant(
            self.ghost, self.registration, effects=effects, platform="darwin")
        with mock.patch.object(aside_participant, "participants", return_value=[registered]):
            install_transaction.recover(self.ghost, journal.txid, participant_factory=factory)
        self.assertTrue(effects.running)
        self.assertIn("start:0", effects.calls)
        self.assertIn("write_enabled:0:.ghost-alice", effects.calls)
        self.assertEqual(install_transaction.unfinished(self.ghost), [])

    def test_ledger_migration_participants_combines_aside_and_blocks_corrupt_manifest(self):
        from installer import participants
        old_root = self.home / "ledger-a"
        new_root = self.home / "ledger-b"
        old_root.mkdir()
        new_root.mkdir()
        manifest = self.ghost / "adapters" / "manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("{not valid json", encoding="utf-8")
        parts, blocked = participants.ledger_migration_participants(
            self.ghost, old_root, new_root, platform="linux"
        )
        self.assertEqual(parts, [])
        self.assertIsNotNone(blocked)
        self.assertIn("manifest", blocked.lower())


class ExternalLoginRootsAndAntigravityPluginTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home / ".config")))
        self.external_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.home / ".aside" / "u" / "0").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)

    @unittest.skipUnless(os.name == "posix", "XDG Desktop Exec needs POSIX paths")
    def test_linux_external_xdg_config_home_roundtrip(self):
        from installer import adapter_install
        xdg = self.external_root / "custom-xdg"
        env = dict(os.environ, XDG_CONFIG_HOME=str(xdg))
        adapter_install.sync("install", home=self.home, platform="linux", env=env)
        desktop = xdg / "autostart" / "ghost-alice-aside-0.desktop"
        self.assertTrue(desktop.is_file(), "External XDG autostart desktop file must be created")
        self.assertFalse(desktop.is_relative_to(self.home))
        text = desktop.read_text(encoding="utf-8")
        self.assertIn("-I -B -X utf8", text)
        manifest = json.loads((self.home / ".ghost-alice/adapters/manifest.json").read_bytes())
        self.assertEqual(manifest["schema"], 2)
        self.assertEqual(manifest["login_roots"]["0"]["root_id"], "xdg_config")
        self.assertEqual(Path(manifest["login_roots"]["0"]["root_path"]), xdg / "autostart")

        # Tampering with external login file must be rejected on repair/uninstall.
        original = desktop.read_bytes()
        desktop.write_bytes(b"user-edited")
        with self.assertRaisesRegex(ValueError, "Edited or unowned"):
            adapter_install.sync("repair", home=self.home, platform="linux", env=env)
        desktop.write_bytes(original)

        adapter_install.sync("uninstall", home=self.home, platform="linux", env=env)
        self.assertFalse(desktop.exists())
        self.assertFalse((self.home / ".ghost-alice/adapters").exists())

    def test_windows_redirected_startup_keeps_visible_console(self):
        self.enterContext(installer_observations())
        from installer import adapter_install, aside_login
        redirected = PureWindowsPath("D:/Redirected/Startup")
        root_id, target, data = aside_login.entry_with_root(
            PureWindowsPath("C:/Users/Alice"),
            "0",
            PureWindowsPath("C:/Users/Alice/.ghost-alice/adapters/bin/aside_sync.py"),
            PureWindowsPath("C:/Users/Alice/.ghost-alice/adapters/aside-0.enabled"),
            "tok-win",
            platform="win32",
            python_executable=PureWindowsPath("C:/Python314/python.exe"),
            known_folder_fn=lambda: redirected,
        )
        self.assertEqual(root_id, "windows_startup")
        self.assertEqual(target, redirected / "Ghost-ALICE Aside 0.cmd")
        text = data.decode("utf-8")
        self.assertTrue(text.startswith("@chcp 65001 >nul || exit /b 1\r\n"))
        self.assertIn("@title Ghost-ALICE Aside 0\r\n", text)
        self.assertIn("-I -B -X utf8", text)

        # Full sync roundtrip with redirected external Startup directory outside home.
        ext_startup = self.external_root / "WinStartup"
        adapter_install.sync(
            "install",
            home=self.home,
            platform="win32",
            known_folder_fn=lambda: ext_startup,
        )
        cmd_file = ext_startup / "Ghost-ALICE Aside 0.cmd"
        self.assertTrue(cmd_file.is_file())
        self.assertIn("@title Ghost-ALICE Aside 0\r\n", cmd_file.read_bytes().decode("utf-8"))
        adapter_install.sync(
            "uninstall",
            home=self.home,
            platform="win32",
            known_folder_fn=lambda: ext_startup,
        )
        self.assertFalse(cmd_file.exists())

    def test_antigravity_global_plugin_installed_without_touching_config_json(self):
        self.enterContext(installer_observations())
        from installer import adapter_install
        config_json = self.home / ".gemini/config/config.json"
        config_json.parent.mkdir(parents=True, exist_ok=True)
        original_cfg = b'{"plugins": {"existing": {"enabled": true}}}\n'
        config_json.write_bytes(original_cfg)

        adapter_install.sync("install", home=self.home)
        plugin_root = self.home / ".gemini/config/plugins/ghost-alice"
        for rel in ("plugin.json", "skills/ghost-alice/SKILL.md", "rules/ghost-alice.md", "hooks.json"):
            self.assertTrue((plugin_root / rel).is_file(), f"Missing plugin file {rel}")
        hooks_data = json.loads((plugin_root / "hooks.json").read_text(encoding="utf-8"))
        cmd = hooks_data["ghost-alice"]["SessionStart"][0]["command"]
        self.assertIn("-I -B -X utf8", cmd)
        self.assertNotIn("/bin/sh -c", cmd)
        # User's config.json must be strictly untouched.
        self.assertEqual(config_json.read_bytes(), original_cfg)
        from platforms.antigravity import plugin as ag_plugin
        validation = ag_plugin.validate_plugin(self.home, check_agy=False)
        self.assertTrue(validation["files_present"], validation)
        self.assertTrue(validation["structure_valid"], validation)
        self.assertEqual(config_json.read_bytes(), original_cfg)

        adapter_install.sync("uninstall", home=self.home)
        self.assertFalse(plugin_root.exists())
        self.assertEqual(config_json.read_bytes(), original_cfg)

    def test_discovery_rejects_leading_zero_profiles_and_ignores_browser_user_data(self):
        from installer import adapter_inventory
        (self.home / ".aside/u/00").mkdir(parents=True)
        (self.home / ".aside/u/01").mkdir(parents=True)
        (self.home / ".aside/u/2").mkdir(parents=True)
        (self.home / "Library/Application Support/Aside/User Data/Profile 1").mkdir(parents=True)
        discovered = adapter_inventory.discover(self.home)
        self.assertEqual(discovered, {"antigravity", "aside:0", "aside:2"})


class AsideSyncHardeningTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ghost = self.home / ".ghost-alice"
        self.ledger = self.ghost / "session-intent"
        self.adapters = self.ghost / "adapters"
        self.script = self.adapters / "bin" / "aside_sync.py"
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "platforms/aside/sync.py", self.script)
        for name in ("_shared", "session-intent-analyzer/scripts"):
            shutil.copytree(
                ROOT / name,
                self.adapters / "skills" / name,
                ignore=shutil.ignore_patterns("tests", "test_*", "__pycache__"),
            )
        self.db_path = self.home / ".aside/u/0/state.db"
        self.db_path.parent.mkdir(parents=True)
        self.db = sqlite3.connect(self.db_path)
        self.addCleanup(self.db.close)
        self.db.executescript(ASIDE_SCHEMA)
        self.db.execute("INSERT INTO projects VALUES('p1', ?)", (str(self.home / "proj"),))
        self.db.commit()

        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("CODEX_", "GHOST_ALICE_", "PYTHONPATH"))
        }
        self.env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            GHOST_ALICE_GHOST_ROOT=str(self.ghost),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(self.ledger),
        )

    def _run_isolated(self, *args: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
        empty_cwd = cwd or Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        return subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(self.script), *args],
            cwd=empty_cwd,
            env=self.env if env is None else env,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_check_profile_runs_the_installed_reader_in_the_requested_home(self):
        from installer import adapter_platform

        other = self.home / "다른 사용자"
        other.mkdir()
        env = dict(self.env, HOME=str(other), USERPROFILE=str(other))
        with mock.patch.dict(os.environ, env, clear=True):
            adapter_platform.check_profile(self.home, "0", python_executable=sys.executable)
            self.assertEqual((os.environ["HOME"], os.environ["USERPROFILE"]), (str(other), str(other)))
        self.assertEqual(list(other.iterdir()), [])
        self.assertFalse(self.ledger.exists())

    def test_managed_reader_rejects_an_unregistered_ledger(self):
        other = self.home / "foreign"
        result = self._run_isolated("--profile", "0", "--check-profile",
                                    env=dict(self.env, GHOST_ALICE_SESSION_INTENT_ROOT=str(other)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected ledger root", result.stderr)
        self.assertFalse(other.exists())

    def test_pending_to_enabled_transition_cannot_look_like_a_stopped_watcher(self):
        from platforms.aside import sync as reader

        lifetime = mock.Mock(spec=Path)
        lifetime.is_symlink.return_value = False
        lifetime.read_text.side_effect = ["pending:waiting", "waiting", "retired"]
        with mock.patch.object(reader.time, "sleep"), mock.patch.object(reader, "_print"), \
                mock.patch.object(reader, "_staged_turns", return_value={}), \
                mock.patch.object(reader, "_consented_tasks_page_sessions", return_value=set()), \
                mock.patch.object(reader, "_profile_changes", return_value=(set(), None, {})) as poll:
            self.assertEqual(reader.watch_profile(self.db_path, None, self.ledger, None, lifetime, "waiting", None), 0)
        poll.assert_called_once()

    def test_pending_marker_cannot_be_used_as_an_active_lifetime_id(self):
        from platforms.aside import sync as reader

        lifetime = self.adapters / "aside-0.enabled"
        lifetime.write_text("pending:waiting", encoding="utf-8")
        self.assertEqual(reader._lifetime_state(lifetime, "pending:waiting"), "stopped")
        self.assertEqual(reader._lifetime_state(lifetime, "waiting"), "pending")

    def test_pending_watcher_acknowledges_binding_without_collecting(self):
        lifetime = self.adapters / "aside-0.enabled"
        lifetime.write_text("pending:waiting", encoding="utf-8")
        run = self._run_isolated("--profile", "0", "--watch-profile",
                                 "--lifetime-file", str(lifetime), "--lifetime-id", "waiting",
                                 "--watch-seconds", "0.2")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(lifetime.with_suffix(".ready").exists())
        ack = json.loads(lifetime.with_suffix(".ready").read_text(encoding="utf-8"))
        self.assertEqual(ack["lifetime_id"], "waiting")
        self.assertEqual(Path(ack["ledger_root"]), self.ledger)
        self.assertGreater(ack["pid"], 0)
        self.assertIsNone(ack["generation"])
        self.assertFalse(self.ledger.exists())
        self.assertEqual(run.stdout, "")

    def test_isolated_execution_and_canonical_profile_id_rejection(self):
        res = self._run_isolated("--profile", "0", "--check-profile")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(json.loads(res.stdout), {"profile": "0", "status": "compatible"})
        for bad_profile in ("00", "01", "١", "../0"):
            with self.subTest(profile=bad_profile):
                bad = self._run_isolated("--profile", bad_profile, "--check-profile")
                self.assertNotEqual(bad.returncode, 0)

    def test_verified_virtual_home_rebase_and_untrusted_home_rejection(self):
        virtual_home = self.home / ".aside" / "runtime" / "home"
        virtual_home.mkdir(parents=True)
        # Verified rebase: installed account reader under self.home/.ghost-alice/adapters/bin/aside_sync.py
        # rebases HOME=self.home/.aside/runtime/home -> self.home after binding conflict check.
        rebased_env = dict(self.env, HOME=str(virtual_home), USERPROFILE=str(virtual_home))
        ok = self._run_isolated("--profile", "0", "--check-profile", env=rebased_env)
        self.assertEqual(ok.returncode, 0, ok.stderr)

        # Binding conflict on original env BEFORE rebase must still reject.
        conflict_rebase_env = dict(rebased_env, GHOST_ALICE_PLATFORM="codex")
        conflict = self._run_isolated("--profile", "0", "--check-profile", env=conflict_rebase_env)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("conflict", conflict.stderr.lower())

        # Detached/foreign copy of sync.py under a different directory MUST NOT rebase virtual home.
        foreign_dir = self.home / "foreign-bin"
        foreign_dir.mkdir()
        foreign_script = foreign_dir / "aside_sync.py"
        shutil.copyfile(self.script, foreign_script)
        shutil.copytree(self.adapters / "skills", foreign_dir.parent / "skills", dirs_exist_ok=True)
        proc_foreign = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(foreign_script), "--profile", "0", "--check-profile"],
            cwd=str(foreign_dir),
            env=rebased_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc_foreign.returncode, 0)
        self.assertIn("virtual", proc_foreign.stderr.lower())

        # Symlinked user home is always rejected.
        link_home = self.home / "linked-home"
        fixture_symlink(link_home, self.home / ".aside", target_is_directory=True)
        link_env = dict(self.env, HOME=str(link_home), USERPROFILE=str(link_home))
        res2 = self._run_isolated("--profile", "0", "--check-profile", env=link_env)
        self.assertNotEqual(res2.returncode, 0)

    def test_binding_conflicts_and_migration_barrier_block_writes(self):
        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger) VALUES('s1', 'p1', ?, ?)",
            (str(self.home / "proj"), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('s1', 't1', ?, ?, 42)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.commit()

        # Conflict in GHOST_ALICE_PLATFORM must block write before opening ledger.
        conflict_env = dict(self.env, GHOST_ALICE_PLATFORM="codex")
        res = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "s1", env=conflict_env)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self.ledger.exists())

        # The installed managed reader must reject foreign GHOST_ALICE_GHOST_ROOT outside this home.
        foreign_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        foreign_ghost = foreign_home / ".ghost-alice"
        foreign_ghost.mkdir(parents=True)
        foreign_env = dict(self.env, GHOST_ALICE_GHOST_ROOT=str(foreign_ghost))
        foreign_res = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "s1", env=foreign_env)
        self.assertNotEqual(foreign_res.returncode, 0)
        self.assertIn("conflict", foreign_res.stderr.lower())
        self.assertFalse(self.ledger.exists())

        # Virtual-home rebase must also reject a foreign GHOST_ALICE_GHOST_ROOT BEFORE rebasing.
        virtual_home = self.home / ".aside" / "runtime" / "home"
        virtual_home.mkdir(parents=True, exist_ok=True)
        foreign_rebase_env = dict(foreign_env, HOME=str(virtual_home), USERPROFILE=str(virtual_home))
        foreign_rebase_res = self._run_isolated("--profile", "0", "--check-profile", env=foreign_rebase_env)
        self.assertNotEqual(foreign_rebase_res.returncode, 0)
        self.assertIn("conflict", foreign_rebase_res.stderr.lower())

        # Isolated tests with GHOST_ALICE_OWNED_ROOT pointing to home or home/.ghost-alice remain allowed.
        owned_env = dict(self.env, GHOST_ALICE_OWNED_ROOT=str(self.home))
        owned_check = self._run_isolated("--profile", "0", "--check-profile", env=owned_env)
        self.assertEqual(owned_check.returncode, 0, owned_check.stderr)

        # The active migration barrier must block writes.
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.ledger,
            destination_root=self.home / "new-ledger",
            generation="gen-1",
            participants=["aside:0"],
        )
        blocked = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "s1")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertFalse(self.ledger.exists())

        # The exact path used by the barrier must match the managed installation.
        for padded in (str(self.ghost) + " ", " " + str(self.ghost), "~/.ghost-alice"):
            with self.subTest(override=padded):
                attempt = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "s1",
                                             env=dict(self.env, GHOST_ALICE_GHOST_ROOT=padded))
                self.assertNotEqual(attempt.returncode, 0)
                self.assertFalse(self.ledger.exists())

        # Clearing barrier allows write to succeed.
        ledger_access.clear_migration_barrier(self.ghost, generation="gen-1")
        ok = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "s1")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["recorded"], 1)

    def test_watch_profile_does_not_advance_previous_on_record_failure(self):
        # Start watcher while migration barrier is active; insert new task; clear barrier;
        # watcher MUST retry and record it because previous[task] did not advance on failure!
        lifetime = self.home / "lifetime"
        lifetime.write_text("tok-as4", encoding="utf-8")
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.ledger,
            destination_root=self.home / "new-ledger",
            generation="gen-as4",
            participants=["aside:0"],
        )
        proc = subprocess.Popen(
            [
                sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                "--profile", "0", "--watch-profile", "--watch-seconds", "8",
                "--lifetime-file", str(lifetime), "--lifetime-id", "tok-as4",
            ],
            cwd=self.home,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(proc.kill)
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready["watching"], "profile")

        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger) VALUES('retry-task', 'p1', ?, ?)",
            (str(self.home / "proj"), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('retry-task', 't1', ?, ?, 42)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.commit()

        # Give watcher time to attempt recording while barrier is active (must fail without advancing cursor).
        time.sleep(1.1)
        self.assertFalse(self.ledger.exists())

        # Clear barrier — watcher must retry the exact same unchanged row and record it!
        ledger_access.clear_migration_barrier(self.ghost, generation="gen-as4")
        recorded_line = proc.stdout.readline()
        self.assertTrue(recorded_line, "Watcher failed to retry after barrier cleared")
        event = json.loads(recorded_line)
        self.assertEqual((event["session_id"], event["recorded"]), ("retry-task", 1))
        lifetime.unlink()
        proc.communicate(timeout=4)

    def test_handoff_finalizes_staged_new_tab_turn_across_watcher_restart(self):
        # Create an unrelated old session AND a new-tab open turn staged via --receipt BEFORE watcher starts.
        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('old-unrelated', 'p1', ?, ?, 10)",
            (str(self.home / "proj"), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('old-unrelated', 't-old', ?, ?, 20)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('staged-newtab', NULL, ?, ?, 10)",
            (str(self.home / "tasks"), USER_NEWTAB),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('staged-newtab', 'turn-nt', ?, NULL, NULL)",
            (PROMPT_JSON,),
        )
        self.db.commit()

        # Stage the new-tab open turn via --receipt before starting a fresh watcher.
        rcpt_res = self._run_isolated(
            "--profile", "0", "--all-projects", "--session-id", "staged-newtab", "--receipt"
        )
        self.assertEqual(rcpt_res.returncode, 0, rcpt_res.stdout + rcpt_res.stderr)
        receipt = json.loads(rcpt_res.stdout)
        self.assertEqual((receipt["session_id"], receipt["turn_id"]), ("staged-newtab", "turn-nt"))

        # Start fresh watcher after restart (both sessions pre-exist with old created_at).
        lifetime = self.home / "lifetime-f05"
        lifetime.write_text("tok-f05", encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                "--profile", "0", "--watch-profile", "--watch-seconds", "8",
                "--lifetime-file", str(lifetime), "--lifetime-id", "tok-f05",
            ],
            cwd=self.home,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(proc.kill)
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready["watching"], "profile")

        # Complete the staged new-tab turn.
        self.db.execute(
            "UPDATE session_turns SET finished_at=99, final_assistant_message=? WHERE session_id='staged-newtab'",
            (REPLY_JSON,),
        )
        self.db.commit()

        # Watcher may emit pending first then completed; wait for recorded == 1.
        recorded_event = None
        for _ in range(4):
            line = proc.stdout.readline()
            if not line:
                break
            item = json.loads(line)
            if item.get("session_id") == "staged-newtab" and item.get("recorded") == 1:
                recorded_event = item
                break
        lifetime.unlink()
        proc.communicate(timeout=4)
        self.assertIsNotNone(recorded_event, "Restarted watcher did not finalize staged new-tab turn")
        with closing(sqlite3.connect((self.ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro", uri=True)) as ldb:
            rows = ldb.execute(
                "SELECT session_id, json_extract(origin_json, '$.observed_input_id') FROM core_reply_origins"
            ).fetchall()
        self.assertEqual(rows, [("staged-newtab", receipt["input_event_id"])])

    def test_new_tab_single_turn_consent_never_expands_to_unstaged_past_or_open_turns(self):
        # The new-tab session has unstaged past completed t1, staged t2, and unstaged open t3.
        prompt_t1 = '[{"role":"user","content":"unstaged past t1 prompt"}]'
        reply_t1 = '[{"role":"assistant","responseId":"resp-t1","stopReason":"stop","content":[{"type":"text","text":"past reply t1"}]}]'
        prompt_t2 = '[{"role":"user","content":"staged t2 prompt"}]'
        reply_t2 = '[{"role":"assistant","responseId":"resp-t2","stopReason":"stop","content":[{"type":"text","text":"staged reply t2"}]}]'
        prompt_t3 = '[{"role":"user","content":"unstaged open t3 prompt"}]'

        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('nt-mixed', NULL, ?, ?, 10)",
            (str(self.home / "tasks"), USER_NEWTAB),
        )
        # Past unstaged completed turn t1 + current open turn t2 (to be staged via --receipt).
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-mixed', 't1', ?, ?, 20)",
            (prompt_t1, reply_t1),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-mixed', 't2', ?, NULL, NULL)",
            (prompt_t2,),
        )
        self.db.commit()

        # Stage ONLY t2 via --receipt.
        rcpt_res = self._run_isolated(
            "--profile", "0", "--all-projects", "--session-id", "nt-mixed", "--receipt"
        )
        self.assertEqual(rcpt_res.returncode, 0, rcpt_res.stdout + rcpt_res.stderr)
        receipt = json.loads(rcpt_res.stdout)
        self.assertEqual((receipt["session_id"], receipt["turn_id"]), ("nt-mixed", "t2"))
        staged_input_id = receipt["input_event_id"]

        # Start watcher after staging t2.
        lifetime = self.home / "lifetime-b01"
        lifetime.write_text("tok-b01", encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                "--profile", "0", "--watch-profile", "--watch-seconds", "8",
                "--lifetime-file", str(lifetime), "--lifetime-id", "tok-b01",
            ],
            cwd=self.home,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(proc.kill)
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready["watching"], "profile")

        # Complete t2 AND immediately open an unstaged t3 in the same new-tab session!
        self.db.execute(
            "UPDATE session_turns SET finished_at=99, final_assistant_message=? WHERE session_id='nt-mixed' AND turn_id='t2'",
            (reply_t2,),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-mixed', 't3', ?, NULL, NULL)",
            (prompt_t3,),
        )
        self.db.commit()

        recorded_event = None
        for _ in range(4):
            line = proc.stdout.readline()
            if not line:
                break
            item = json.loads(line)
            if item.get("session_id") == "nt-mixed" and item.get("recorded") == 1:
                recorded_event = item
                break
        # Let another poll tick elapse to verify unstaged t3 is NEVER picked up even if t3 also completes.
        self.db.execute(
            "UPDATE session_turns SET finished_at=120, final_assistant_message=? WHERE session_id='nt-mixed' AND turn_id='t3'",
            (REPLY_JSON,),
        )
        self.db.commit()
        time.sleep(0.8)
        lifetime.unlink()
        proc.communicate(timeout=4)

        self.assertIsNotNone(recorded_event, "Watcher did not finalize staged new-tab turn t2")
        self.assertNotIn("input_event_id", recorded_event)

        with closing(sqlite3.connect((self.ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro", uri=True)) as ldb:
            inputs = ldb.execute(
                "SELECT input_event_id, input_text FROM core_input_texts WHERE session_id='nt-mixed'"
            ).fetchall()
            origins = ldb.execute(
                "SELECT json_extract(origin_json, '$.turn_id'), json_extract(origin_json, '$.observed_input_id') "
                "FROM core_reply_origins WHERE session_id='nt-mixed'"
            ).fetchall()

        core = ledger_access.load_ledger()
        state = core.read_session_state(root=self.ledger, platform="aside", session_id="nt-mixed")

        # Only the staged turn t2 may be finalized. Leave t1, t3 and the current input untouched.
        self.assertEqual(inputs, [(staged_input_id, "staged t2 prompt")])
        self.assertEqual(origins, [("t2", staged_input_id)])
        self.assertEqual(state["latest_input_event_id"], staged_input_id)

        self.db.execute("INSERT INTO session_turns(session_id,turn_id,user_message) VALUES('nt-mixed','t4',?)",
                        (PROMPT_JSON,))
        self.db.commit()
        followup = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "nt-mixed", "--receipt")
        self.assertEqual(followup.returncode, 0, followup.stderr)
        self.assertEqual(json.loads(followup.stdout)["turn_id"], "t4")
        with closing(sqlite3.connect(self.ledger / "ghost-state.sqlite3")) as ldb:
            origin, = ldb.execute("SELECT origin_json FROM core_reply_origins WHERE session_id='nt-mixed'").fetchone()
        self.assertEqual(json.loads(origin)["source_profile"], "0")
        self.assertEqual(json.loads(origin)["trigger"], "new-tab")

        # Also verify single-shot sync() (receipt=False) on another mixed new-tab session never expands consent.
        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('nt-sync-only', NULL, ?, ?, 10)",
            (str(self.home / "tasks"), USER_NEWTAB),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-sync-only', 't1', ?, ?, 20)",
            (prompt_t1, reply_t1),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-sync-only', 't2', ?, NULL, NULL)",
            (prompt_t2,),
        )
        self.db.commit()
        rcpt2 = json.loads(
            self._run_isolated("--profile", "0", "--all-projects", "--session-id", "nt-sync-only", "--receipt").stdout
        )
        self.db.execute(
            "UPDATE session_turns SET finished_at=99, final_assistant_message=? WHERE session_id='nt-sync-only' AND turn_id='t2'",
            (reply_t2,),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('nt-sync-only', 't3', ?, NULL, NULL)",
            (prompt_t3,),
        )
        self.db.commit()
        sync_res = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "nt-sync-only")
        self.assertEqual(sync_res.returncode, 0, sync_res.stdout + sync_res.stderr)
        sync_out = json.loads(sync_res.stdout)
        self.assertEqual(sync_out["recorded"], 1)
        self.assertNotIn("input_event_id", sync_out)
        with closing(sqlite3.connect((self.ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro", uri=True)) as ldb:
            sync_inputs = ldb.execute(
                "SELECT input_event_id, input_text FROM core_input_texts WHERE session_id='nt-sync-only'"
            ).fetchall()
            sync_origins = ldb.execute(
                "SELECT json_extract(origin_json, '$.turn_id'), json_extract(origin_json, '$.observed_input_id') "
                "FROM core_reply_origins WHERE session_id='nt-sync-only'"
            ).fetchall()
        self.assertEqual(sync_inputs, [(rcpt2["input_event_id"], "staged t2 prompt")])
        self.assertEqual(sync_origins, [("t2", rcpt2["input_event_id"])])
        state2 = core.read_session_state(root=self.ledger, platform="aside", session_id="nt-sync-only")
        self.assertEqual(state2["latest_input_event_id"], rcpt2["input_event_id"])

    def test_receipt_on_old_tasks_page_does_not_authorize_session_history(self):
        from platforms.aside import sync as reader
        self.db.execute("INSERT INTO sessions(id,cwd,trigger,created_at) VALUES('old',?,?,10)",
                        (str(self.home), USER_TASKS))
        self.db.execute("INSERT INTO session_turns(session_id,turn_id,user_message) VALUES('old','t2',?)",
                        (PROMPT_JSON,))
        self.db.commit()
        staged = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "old", "--receipt")
        self.assertEqual(staged.returncode, 0, staged.stderr)
        self.assertNotIn("old", reader._consented_tasks_page_sessions(self.ledger, "0", "scope"))
        turns = reader._staged_turns(self.ledger, "0")
        baseline, since, _ = reader._profile_changes(self.db_path, None, None, {}, None, staged_turns=turns)
        self.db.execute("UPDATE session_turns SET finished_at=20,final_assistant_message=?", (REPLY_JSON,))
        self.db.execute("INSERT INTO session_turns(session_id,turn_id,user_message) VALUES('old','t3',?)",
                        (PROMPT_JSON,))
        self.db.commit()
        _, _, changed = reader._profile_changes(self.db_path, baseline, since, {}, None, staged_turns=turns)
        _, pairs, pending = changed["old"]
        self.assertIsNone(pending)
        self.assertEqual([p["turn_id"] for p in pairs], ["t2"])
        self.assertTrue(pairs[0]["reply_only"])

    def test_legacy_tasks_page_input_needs_explicit_evidence_or_receipt_reissue(self):
        from platforms.aside import sync as reader

        self.db.execute("INSERT INTO sessions(id,cwd,trigger) VALUES('ambiguous',?,?)", (str(self.home), USER_TASKS))
        self.db.execute("INSERT INTO session_turns(session_id,turn_id,user_message) VALUES('ambiguous','pending',?)",
                        (PROMPT_JSON,))
        self.db.commit()
        with mock.patch.dict(os.environ, self.env, clear=True):
            core = ledger_access.load_ledger()
            with core.storage_transaction(self.ledger) as db:
                owner = dict(root=self.ledger, platform="aside", transaction=db)
                pending = dict(source_profile="0", trigger="tasks-page", turn_id="pending", prompt="private prompt body")
                # Older installations used the same host-turn path for receipts and automatic inputs.
                old = core.record_host_input(**owner, session_id="ambiguous", **pending)
                selected = core.record_host_input(**owner, session_id="selected", **pending)
                core.record_turn(**owner, session_id="selected", recording_path="aside-exchange",
                                 expected_input_event_id=selected["input_event_id"], intent_delta={"current_goal": "test"})
                core.record_host_input(**owner, session_id="legacy-tab", **{**pending, "trigger": "new-tab"})
                core.record_host_input(**owner, session_id="unscoped", **pending, profile_watch=True)
        self.assertEqual(set(reader._staged_turns(self.ledger, "0")), {"legacy-tab", "selected"})
        for _ in range(2):
            result = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "ambiguous", "--receipt")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["input_event_id"], old["input_event_id"])
        self.assertEqual(set(reader._staged_turns(self.ledger, "0")), {"legacy-tab", "selected", "ambiguous"})
        with closing(sqlite3.connect(self.ledger / "ghost-state.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM core_input_texts WHERE session_id='ambiguous'").fetchone(),
                             (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM intent_events WHERE session_id='ambiguous'").fetchone(),
                             (2,))

    def test_renewed_watcher_skips_revoked_turns_and_accepts_new_tasks(self):
        lifetime = self.adapters / "aside-0.enabled"

        def start(token):
            lifetime.write_text(token, encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                 "--profile", "0", "--watch-profile", "--watch-seconds", "8",
                 "--lifetime-file", str(lifetime), "--lifetime-id", token],
                cwd=self.home, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            self.addCleanup(proc.kill)
            self.assertEqual(json.loads(proc.stdout.readline())["watching"], "profile")
            return proc

        def new_task(session):
            self.db.execute("INSERT INTO sessions(id,cwd,trigger) VALUES(?,?,?)",
                            (session, str(self.home), USER_TASKS))

        def turn(session, turn_id, *, finished=True):
            self.db.execute(
                "INSERT INTO session_turns(session_id,turn_id,user_message,final_assistant_message,finished_at) "
                "VALUES(?,?,?,?,?)", (session, turn_id, PROMPT_JSON,
                                      REPLY_JSON.replace("resp-1", turn_id) if finished else None,
                                      100 if finished else None))

        def retire(proc, expected):
            while line := proc.stdout.readline():
                if json.loads(line).get("session_id") == expected:
                    break
            lifetime.unlink()
            _, errors = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, errors)
            self.assertTrue(line, errors)

        first = start("consent-A")
        new_task("existing")
        turn("existing", "t1")
        self.db.commit()
        retire(first, "existing")
        resumed = start("consent-A")
        turn("existing", "t2")
        turn("existing", "pending", finished=False)
        self.db.commit()
        retire(resumed, "existing")

        # An automatic pending input from the resumed reader must not become an explicit receipt.
        self.db.execute("UPDATE session_turns SET final_assistant_message=?,finished_at=101 WHERE turn_id='pending'",
                        (REPLY_JSON,))
        turn("existing", "revoked")
        new_task("unrelated")
        turn("unrelated", "unrelated")
        self.db.commit()
        renewed = start("consent-B")
        new_task("fresh")
        turn("fresh", "fresh")
        self.db.commit()
        retire(renewed, "fresh")
        with closing(sqlite3.connect(self.ledger / "ghost-state.sqlite3")) as db:
            replies = db.execute("SELECT json_extract(origin_json,'$.turn_id') FROM core_reply_origins").fetchall()
            self.assertCountEqual(replies, [("t1",), ("t2",), ("fresh",)])
            events = db.execute("SELECT event_json FROM intent_events").fetchall()
            self.assertNotIn("consent-A", str(events))
            self.assertNotIn("consent-B", str(events))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM core_input_texts").fetchone()[0], 4)

    def test_consented_tasks_page_session_survives_watcher_restart_without_unrelated_history(self):
        # The tasks-page session with completed t1 recorded before restart must observe t2 after restart,
        # while an unrelated historical tasks-page session stays excluded.
        prompt_t1 = '[{"role":"user","content":"tasks page turn 1"}]'
        reply_t1 = '[{"role":"assistant","responseId":"resp-tp-1","stopReason":"stop","content":[{"type":"text","text":"reply tp 1"}]}]'
        prompt_t2 = '[{"role":"user","content":"tasks page turn 2"}]'
        reply_t2 = '[{"role":"assistant","responseId":"resp-tp-2","stopReason":"stop","content":[{"type":"text","text":"reply tp 2"}]}]'

        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('old-unrelated', 'p1', ?, ?, 10)",
            (str(self.home / "proj"), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('old-unrelated', 't-old', ?, ?, 20)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger, created_at) VALUES('consented-tp', 'p1', ?, ?, 10)",
            (str(self.home / "proj"), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('consented-tp', 't1', ?, ?, 20)",
            (prompt_t1, reply_t1),
        )
        self.db.commit()

        # Copying a task once must not grant the automatic watcher access on restart.
        from platforms.aside import sync as reader
        first = self._run_isolated("--profile", "0", "--all-projects", "--session-id", "old-unrelated")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        scope = reader.source_reference.text_digest("tok-b11")
        self.assertNotIn("old-unrelated", reader._consented_tasks_page_sessions(self.ledger, "0", scope))
        with mock.patch.dict(os.environ, self.env, clear=True):
            core = ledger_access.load_ledger()
            opened = dict(turn_id="t1", trigger="tasks-page", prompt="tasks page turn 1")
            reader._record(self.db_path, "consented-tp", core, self.ledger, [], opened,
                           home=self.home, profile_watch=True, watch_scope=scope)
            self.assertEqual(reader._consented_tasks_page_sessions(self.ledger, "0", scope), {"consented-tp"})
            reader._record(self.db_path, "consented-tp", core, self.ledger,
                           [dict(opened, response_id="resp-tp-1", text="reply tp 1")], None,
                           home=self.home, profile_watch=True, watch_scope=scope)

        # Restart fresh watcher when both old-unrelated and consented-tp pre-exist with old created_at=10.
        lifetime = self.home / "lifetime-b11"
        lifetime.write_text("tok-b11", encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                "--profile", "0", "--watch-profile", "--watch-seconds", "8",
                "--lifetime-file", str(lifetime), "--lifetime-id", "tok-b11",
            ],
            cwd=self.home,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(proc.kill)
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready["watching"], "profile")

        # Turn t2 arrives on consented-tp AND a new turn arrives on old-unrelated (still excluded!).
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('consented-tp', 't2', ?, ?, 150)",
            (prompt_t2, reply_t2),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('old-unrelated', 't-old-2', ?, ?, 150)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.commit()

        recorded_event = None
        for _ in range(4):
            line = proc.stdout.readline()
            if not line:
                break
            item = json.loads(line)
            if item.get("session_id") == "consented-tp" and item.get("recorded") == 1:
                recorded_event = item
                break
        lifetime.unlink()
        proc.communicate(timeout=4)

        self.assertIsNotNone(recorded_event, "Restarted watcher did not record t2 for consented tasks-page session")
        with closing(sqlite3.connect((self.ledger / "ghost-state.sqlite3").as_uri() + "?mode=ro", uri=True)) as ldb:
            recorded_turns = ldb.execute(
                "SELECT session_id, json_extract(origin_json, '$.turn_id') FROM core_reply_origins ORDER BY rowid"
            ).fetchall()
        self.assertCountEqual(recorded_turns, [("consented-tp", "t1"), ("consented-tp", "t2"),
                                               ("old-unrelated", "t-old")])

    def test_project_watch_retries_after_migration_barrier_without_advancing_previous(self):
        # Project --watch-project must not advance previous when a migration barrier blocks writes.
        project = self.home / "proj"
        project.mkdir(exist_ok=True)
        proj_script = project / ".agents" / "ghost-alice" / "aside_sync.py"
        proj_script.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "platforms/aside/sync.py", proj_script)
        for name in ("_shared", "session-intent-analyzer/scripts"):
            shutil.copytree(
                ROOT / name,
                project / ".agents" / "skills" / name,
                ignore=shutil.ignore_patterns("tests", "test_*", "__pycache__"),
            )
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.ledger,
            destination_root=self.home / "new-ledger",
            generation="gen-n02",
            participants=["aside:0"],
        )
        proc = subprocess.Popen(
            [
                sys.executable, "-I", "-B", "-X", "utf8", str(proj_script),
                "--profile", "0", "--watch-project", "--watch-seconds", "8",
            ],
            cwd=project,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(proc.kill)
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready["watching"], "project")

        self.db.execute(
            "INSERT INTO sessions(id, project_id, cwd, trigger) VALUES('proj-retry', 'p1', ?, ?)",
            (str(project), USER_TASKS),
        )
        self.db.execute(
            "INSERT INTO session_turns(session_id, turn_id, user_message, final_assistant_message, finished_at) "
            "VALUES('proj-retry', 't1', ?, ?, 42)",
            (PROMPT_JSON, REPLY_JSON),
        )
        self.db.commit()

        time.sleep(1.1)
        self.assertFalse(self.ledger.exists())

        ledger_access.clear_migration_barrier(self.ghost, generation="gen-n02")
        line = proc.stdout.readline()
        self.assertTrue(line, "Project watcher failed to retry after barrier cleared")
        event = json.loads(line)
        self.assertEqual((event["session_id"], event["recorded"]), ("proj-retry", 1))
        proc.terminate()
        proc.communicate(timeout=4)


class ProjectAdapterExtendedActionsTests(unittest.TestCase):
    def test_status_update_and_repair_actions(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = tmp / "proj"
        project.mkdir()
        script = ROOT / "scripts/project_adapters.py"

        def cli(*args: str, ok: bool = True) -> str:
            res = subprocess.run(
                [sys.executable, "-B", str(script), *args, "--project", str(project)],
                cwd=tmp,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(res.returncode == 0, ok, res.stdout + res.stderr)
            return res.stdout

        cli("install", "aside")
        status_out = cli("status", "aside")
        self.assertIn("aside", status_out)
        # Missing managed file repaired via repair without overwriting edited files.
        router = project / ".agents/skills/task-router/SKILL.md"
        router.unlink()
        cli("repair", "aside")
        self.assertTrue(router.is_file())
        cli("update", "aside")
        cli("doctor", "aside")
        cli("uninstall", "aside")


class TargetHostIsolationAndExternalRootTests(unittest.TestCase):
    def _make_python_link(self, root: Path, name: str) -> Path:
        link = root / name / ("python.exe" if os.name == "nt" else "python3")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(sys.executable)
        return link

    @unittest.skipUnless(os.name == "posix", "POSIX symlinked python executables and chmod modes")
    def test_uninstall_aside_with_different_python_makes_zero_changes_to_antigravity(self):
        from installer import adapter_install, adapter_plan

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = tmp / "home"
        (home / ".gemini" / "antigravity").mkdir(parents=True)
        old_py = self._make_python_link(tmp / "pythons", "old")
        new_py = self._make_python_link(tmp / "pythons", "new")

        res_install = adapter_install.sync(
            "install",
            home=home,
            platform="darwin",
            target_hosts=("antigravity",),
            python_executable=str(old_py),
        )
        self.assertEqual(res_install.hosts, ("antigravity",))

        tracked_paths = (
            home / ".gemini/config/plugins/ghost-alice/hooks.json",
            home / ".gemini/config/plugins/ghost-alice/plugin.json",
            home / ".gemini/config/plugins/ghost-alice/rules/ghost-alice.md",
            home / ".gemini/config/plugins/ghost-alice/skills/ghost-alice/SKILL.md",
            home / ".gemini/config/hooks.json",
            home / ".gemini/config/rules/ghost-alice.md",
            home / ".gemini/config/skills/ghost-alice/SKILL.md",
            home / ".ghost-alice/adapters/bin/intent.py",
            home / ".ghost-alice/adapters/common-governance.md",
            home / ".ghost-alice/adapters/manifest.json",
        )
        before_bytes = {p: p.read_bytes() for p in tracked_paths}
        self.assertIn(str(old_py).encode("utf-8"), before_bytes[home / ".gemini/config/plugins/ghost-alice/hooks.json"])
        self.assertIn(str(old_py).encode("utf-8"), before_bytes[home / ".gemini/config/hooks.json"])
        self.assertIn(str(old_py).encode("utf-8"), before_bytes[home / ".ghost-alice/adapters/manifest.json"])

        captured_plans = []
        orig_plan = adapter_plan.plan_global_sync

        def capture_plan(*args, **kwargs):
            plan = orig_plan(*args, **kwargs)
            captured_plans.append(plan)
            return plan

        with mock.patch.object(adapter_plan, "plan_global_sync", side_effect=capture_plan):
            res_uninstall = adapter_install.sync(
                "uninstall",
                home=home,
                platform="darwin",
                target_hosts=("aside",),
                python_executable=str(new_py),
            )

        self.assertEqual(len(captured_plans), 1)
        self.assertEqual(captured_plans[0].changes, (), f"Unexpected changes: {captured_plans[0].changes}")
        self.assertEqual(res_uninstall.changed_paths, ())
        self.assertEqual(res_uninstall.hosts, ("antigravity",))
        for path, expected in before_bytes.items():
            with self.subTest(path=str(path.relative_to(home))):
                self.assertEqual(path.read_bytes(), expected)
                self.assertNotIn(str(new_py).encode("utf-8"), path.read_bytes())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinked python executables and macOS launcher modes")
    def test_repair_antigravity_with_different_python_preserves_all_aside_assets_and_modes(self):
        import stat
        from installer import adapter_install, adapter_platform

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = tmp / "home"
        (home / ".gemini" / "antigravity").mkdir(parents=True)
        (home / ".aside" / "u" / "0").mkdir(parents=True)
        old_py = self._make_python_link(tmp / "pythons", "old")
        new_py = self._make_python_link(tmp / "pythons", "new")

        adapter_install.sync(
            "install",
            home=home,
            platform="darwin",
            python_executable=str(old_py),
        )
        launcher = home / ".ghost-alice/adapters/bin/Ghost-ALICE Aside 0"
        aside_paths = (
            home / ".aside/u/0/AGENTS.md",
            home / ".aside/u/0/skills/ghost-alice/SKILL.md",
            home / ".ghost-alice/adapters/aside-0.enabled",
            home / "Library/LaunchAgents/org.ghost-alice.aside.0.plist",
            launcher,
            home / ".ghost-alice/adapters/bin/aside_sync.py",
        )
        aside_before = {p: p.read_bytes() for p in aside_paths}
        launcher_mode_before = stat.S_IMODE(launcher.stat().st_mode)
        self.assertEqual(launcher_mode_before, 0o700)
        manifest_before = json.loads((home / ".ghost-alice/adapters/manifest.json").read_bytes())

        # Remove one Antigravity file so repair genuinely repairs Antigravity with new_py.
        ag_rule = home / ".gemini/config/rules/ghost-alice.md"
        ag_rule.unlink()

        with mock.patch.object(adapter_platform.DefaultAdapterEffects, "start_watcher") as start_mock:
            res = adapter_install.sync(
                "repair",
                home=home,
                platform="darwin",
                start=True,
                target_hosts=("antigravity",),
                python_executable=str(new_py),
            )

        start_mock.assert_not_called()
        self.assertEqual(res.started_pids, {})
        self.assertEqual(res.hosts, ("antigravity", "aside:0"))
        self.assertTrue(ag_rule.is_file())
        self.assertIn(str(new_py).encode("utf-8"), (home / ".gemini/config/hooks.json").read_bytes())
        self.assertIn(
            str(new_py).encode("utf-8"),
            (home / ".gemini/config/plugins/ghost-alice/hooks.json").read_bytes(),
        )
        for path, expected in aside_before.items():
            with self.subTest(path=str(path.relative_to(home))):
                self.assertEqual(path.read_bytes(), expected)
                self.assertNotIn(path, res.changed_paths)
        self.assertEqual(stat.S_IMODE(launcher.stat().st_mode), 0o700)
        manifest_after = json.loads((home / ".ghost-alice/adapters/manifest.json").read_bytes())
        self.assertEqual(manifest_after["login"], manifest_before["login"])
        self.assertEqual(manifest_after["rules"], manifest_before["rules"])
        self.assertEqual(manifest_after["login_roots"], manifest_before["login_roots"])
        self.assertEqual(manifest_after["launchers"], manifest_before["launchers"])
        from installer import aside_participant
        reg = aside_participant._registration_from_manifest(
            home / ".ghost-alice", "0", manifest_after["login"]["0"], manifest_after, platform="darwin")
        self.assertEqual(reg["python_executable"], str(old_py))
        self.assertEqual(manifest_after["python_executables"]["antigravity"], str(new_py))

        # Partial uninstall of Aside with new_py must also keep Antigravity plugin/hooks/shared files untouched
        # and preserve manifest python_executable from the last mutable install/repair.
        ag_before_rm = {
            p: p.read_bytes()
            for p in (
                home / ".gemini/config/plugins/ghost-alice/hooks.json",
                home / ".gemini/config/hooks.json",
                home / ".ghost-alice/adapters/bin/intent.py",
                home / ".ghost-alice/adapters/common-governance.md",
            )
        }
        third_py = self._make_python_link(tmp / "pythons", "third")
        res_rm = adapter_install.sync(
            "uninstall",
            home=home,
            platform="darwin",
            target_hosts=("aside",),
            python_executable=str(third_py),
        )
        self.assertEqual(res_rm.hosts, ("antigravity",))
        for path, expected in ag_before_rm.items():
            self.assertEqual(path.read_bytes(), expected)
            self.assertNotIn(path, res_rm.changed_paths)
        manifest_after_rm = json.loads((home / ".ghost-alice/adapters/manifest.json").read_bytes())
        self.assertEqual(manifest_after_rm["python_executable"], str(new_py))
        self.assertNotIn(str(third_py), json.dumps(manifest_after_rm))

        # External Linux Aside login file is also strictly untouched during Antigravity repair with new_py.
        home_linux = tmp / "home-linux"
        (home_linux / ".gemini" / "antigravity").mkdir(parents=True)
        (home_linux / ".aside" / "u" / "0").mkdir(parents=True)
        xdg = tmp / "xdg-b12"
        env_linux = dict(os.environ, XDG_CONFIG_HOME=str(xdg))
        adapter_install.sync(
            "install",
            home=home_linux,
            platform="linux",
            env=env_linux,
            python_executable=str(old_py),
        )
        ext_desktop = xdg / "autostart" / "ghost-alice-aside-0.desktop"
        ext_before = ext_desktop.read_bytes()
        res_linux_repair = adapter_install.sync(
            "repair",
            home=home_linux,
            platform="linux",
            env=env_linux,
            target_hosts=("antigravity",),
            python_executable=str(new_py),
        )
        self.assertEqual(ext_desktop.read_bytes(), ext_before)
        self.assertNotIn(ext_desktop, res_linux_repair.changed_paths)
        self.assertEqual(res_linux_repair.warnings, ())

    def test_pure_plan_global_sync_preserves_untouched_host_with_unfiltered_runtime_files(self):
        from installer import adapter_plan
        from installer.adapter_model import AdapterInventory, BASE, CONFIG, HOOKS, INTENT, PLUGIN_REL_ROOT

        home = PurePosixPath("/tmp/pure-b12-home")
        old_py = "/old/python3"
        new_py = "/new/python3"
        plugin_files = adapter_plan.render_default_antigravity_plugin(
            home, python_executable=old_py, platform="darwin"
        )
        body = adapter_plan.instructions("antigravity")
        ag_skill = (
            b"---\nname: ghost-alice\n"
            b"description: Apply Ghost-ALICE governance and locate Core skills for this user.\n"
            b"---\n\n" + body + b"\n"
        )
        old_files = {
            f"{BASE}/common-governance.md": b"old common\n",
            INTENT: b"old intent\n",
            f"{CONFIG}/skills/ghost-alice/SKILL.md": ag_skill,
            f"{CONFIG}/rules/ghost-alice.md": body + b"\n",
            **plugin_files,
        }
        desired_hooks = adapter_plan.antigravity_global_hooks(home, python_executable=old_py, platform="darwin")
        hooks_raw = adapter_plan.merge_hooks_json(None, None, desired_hooks, True)
        manifest_dict = {
            "schema": 2,
            "profiles": ["antigravity"],
            "files": {k: adapter_plan.digest(v) for k, v in old_files.items()},
            "rules": {},
            "hook": {"hash": adapter_plan.hooks_fingerprint(desired_hooks), "created": True},
            "login": {},
            "login_roots": {},
            "python_executable": old_py,
            "created_dirs": sorted([BASE, f"{BASE}/bin", CONFIG, PLUGIN_REL_ROOT]),
        }
        manifest_raw = adapter_plan.manifest_bytes(manifest_dict, platform="darwin")
        inv = AdapterInventory(
            home=home,
            platform="darwin",
            discovered_profiles=frozenset({"antigravity"}),
            manifest_raw=manifest_raw,
            manifest=manifest_dict,
            current_files=old_files,
            current_modes={},
            current_external_login={},
            current_rules={},
            current_hooks=hooks_raw,
            dir_kinds={d: "directory" for d in manifest_dict["created_dirs"]},
            python_executable=new_py,
        )
        plan = adapter_plan.plan_global_sync(
            "uninstall",
            inv,
            runtime_files={f"{BASE}/common-governance.md": b"NEW COMMON\n", INTENT: b"NEW INTENT\n"},
            login_specs={},
            launcher_bytes={},
            plugin_files=None,
            target_hosts=("aside",),
        )
        self.assertEqual(plan.changes, ())
        self.assertEqual(plan.manifest_bytes, manifest_raw)

    @staticmethod
    def _login_options(root):
        if os.name == "nt":
            return dict(platform="win32", known_folder_fn=lambda: root / "autostart")
        return dict(platform="linux", env=dict(os.environ, XDG_CONFIG_HOME=str(root)))

    @staticmethod
    def _login_path(root):
        filename = "Ghost-ALICE Aside 0.cmd" if os.name == "nt" else "ghost-alice-aside-0.desktop"
        return root / "autostart" / filename

    def test_moved_in_home_login_root_preserves_file_and_warns(self):
        self.enterContext(installer_observations())
        from installer import adapter_install
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (home / ".aside/u/0").mkdir(parents=True)
        old = home / "old-xdg"
        adapter_install.sync("install", home=home, **self._login_options(old))
        item = self._login_path(old)
        before = item.read_bytes()
        result = adapter_install.sync("uninstall", home=home, **self._login_options(home / "new-xdg"))
        self.assertTrue(item.is_file())
        self.assertEqual(item.read_bytes(), before)
        self.assertTrue(any(str(item) in msg for msg in result.warnings))

    def test_project_aside_changes_keep_antigravity_hook_and_scripts(self):
        from installer import adapter_transaction as tx
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tx.run_project(project, "install", {"antigravity", "aside"}, intent=True, observe=True)
        assets = [project / rel for rel in (tx.HOOKS, tx.INTENT, tx.OBSERVER)]
        original = [p.read_bytes() for p in assets]
        with mock.patch.object(sys, "executable", str(project / "new python")):
            for action in ("update", "repair", "uninstall"):
                with self.subTest(action=action):
                    tx.run_project(project, action, {"aside"})
                    self.assertEqual(original, [p.read_bytes() for p in assets])

    def test_moved_external_login_root_preserves_old_file_with_warning_and_matching_uninstall_removes(self):
        self.enterContext(installer_observations())
        from installer import adapter_install

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home1 = tmp / "home1"
        (home1 / ".aside" / "u" / "0").mkdir(parents=True)
        xdg_old = tmp / "xdg-old"
        xdg_new = tmp / "xdg-new"
        env_old = self._login_options(xdg_old)
        env_new = self._login_options(xdg_new)

        # 1. Install with XDG_CONFIG_HOME=xdg-old, then move to xdg-new and UNINSTALL -> old file preserved + warning.
        adapter_install.sync("install", home=home1, **env_old)
        old_desktop = self._login_path(xdg_old)
        self.assertTrue(old_desktop.is_file())
        old_bytes = old_desktop.read_bytes()

        res_uninstall = adapter_install.sync("uninstall", home=home1, **env_new)
        self.assertTrue(old_desktop.is_file(), "Old external login file under moved root must NOT be deleted")
        self.assertEqual(old_desktop.read_bytes(), old_bytes)
        self.assertTrue(res_uninstall.warnings, "Expected deferred warning when old external root mismatches live root")
        self.assertTrue(any(str(old_desktop) in w for w in res_uninstall.warnings), res_uninstall.warnings)

        # 2. Install with xdg-old2, then move to xdg-new2 and INSTALL -> old file preserved + warning, new file created.
        home2 = tmp / "home2"
        (home2 / ".aside" / "u" / "0").mkdir(parents=True)
        xdg_old2 = tmp / "xdg-old2"
        xdg_new2 = tmp / "xdg-new2"
        env_old2 = self._login_options(xdg_old2)
        env_new2 = self._login_options(xdg_new2)

        adapter_install.sync("install", home=home2, **env_old2)
        old_desktop2 = self._login_path(xdg_old2)
        old_bytes2 = old_desktop2.read_bytes()

        res_move = adapter_install.sync("install", home=home2, **env_new2)
        new_desktop2 = self._login_path(xdg_new2)
        self.assertTrue(old_desktop2.is_file(), "Old external login file must be preserved when root moves on install")
        self.assertEqual(old_desktop2.read_bytes(), old_bytes2)
        self.assertTrue(new_desktop2.is_file(), "New external login file must be created under live OS-approved root")
        self.assertTrue(res_move.warnings, "Expected deferred warning when moving external login root")
        self.assertTrue(any(str(old_desktop2) in w for w in res_move.warnings), res_move.warnings)

        # 3. Uninstall when live XDG_CONFIG_HOME matches xdg-new2 -> cleanly removes new_desktop2 with zero warnings!
        res_clean = adapter_install.sync("uninstall", home=home2, **env_new2)
        self.assertFalse(new_desktop2.exists(), "Matching live external login file must be cleanly removed on uninstall")
        self.assertEqual(res_clean.warnings, ())
        self.assertTrue(old_desktop2.is_file())

        # 4. Uninstall when resolve_login_root fails -> preserves external login file with warning!
        home3 = tmp / "home3"
        (home3 / ".aside" / "u" / "0").mkdir(parents=True)
        ext_startup = tmp / "WinStartup"
        adapter_install.sync("install", home=home3, platform="win32", known_folder_fn=lambda: ext_startup)
        cmd_file = ext_startup / "Ghost-ALICE Aside 0.cmd"
        self.assertTrue(cmd_file.is_file())
        cmd_bytes = cmd_file.read_bytes()

        def failing_known_folder():
            raise OSError("Startup folder lookup failed")

        res_fail = adapter_install.sync("uninstall", home=home3, platform="win32", known_folder_fn=failing_known_folder)
        self.assertTrue(cmd_file.is_file(), "External file must be preserved when live login root lookup fails")
        self.assertEqual(cmd_file.read_bytes(), cmd_bytes)
        self.assertTrue(res_fail.warnings)

    def test_inventory_rejects_platform_mismatched_login_root_id(self):
        from installer import adapter_install, adapter_inventory

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = tmp / "home"
        (home / ".aside" / "u" / "0").mkdir(parents=True)
        xdg = tmp / "xdg"
        adapter_install.sync("install", home=home, **self._login_options(xdg))
        manifest_path = home / ".ghost-alice/adapters/manifest.json"
        base_manifest = json.loads(manifest_path.read_bytes())

        # Reject windows_startup on darwin, xdg_config on win32, launch_agents on linux, and external home root_id.
        mismatches = [
            ("darwin", "windows_startup", "org.ghost-alice.aside.0.plist"),
            ("win32", "xdg_config", "Ghost-ALICE Aside 0.cmd"),
            ("linux", "launch_agents", "ghost-alice-aside-0.desktop"),
            ("linux", "home", "ghost-alice-aside-0.desktop"),
        ]
        for plat, bad_root_id, filename in mismatches:
            with self.subTest(platform=plat, root_id=bad_root_id):
                mutated = json.loads(json.dumps(base_manifest))
                mutated["login_roots"]["0"] = {
                    "root_id": bad_root_id,
                    "root_path": str(xdg / "autostart"),
                    "rel_path": filename,
                    "hash": "a" * 64,
                }
                with self.assertRaisesRegex(ValueError, "Invalid user adapter manifest"):
                    adapter_inventory.load_manifest(json.dumps(mutated).encode("utf-8"), home, platform=plat)


class PackagedProjectCliTests(unittest.TestCase):
    def _build_installed_package(self, dest_core: Path, *, with_version_json: bool = True) -> Path:
        from installer import selection

        dest_core.mkdir(parents=True, exist_ok=True)
        ignore = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "tests", "test_*")
        for rel in (*selection.ALL_SKILLS, "_shared", "platforms", "skill-catalog"):
            src = ROOT / rel
            if src.is_dir():
                shutil.copytree(src, dest_core / rel, ignore=ignore)
        shutil.copyfile(ROOT / "VERSION", dest_core / "VERSION")
        self.assertFalse((dest_core / ".git").exists())

        if with_version_json:
            files_map: dict[str, str] = {}
            for path in sorted(dest_core.rglob("*")):
                if path.is_file():
                    rel_str = "core/" + path.relative_to(dest_core).as_posix()
                    files_map[rel_str] = install_transaction._file_hash(path)
            (dest_core.parent / "version.json").write_text(
                json.dumps({"files": files_map, "sources": ["core"], "status": "active"}, sort_keys=True),
                encoding="utf-8",
            )
        return dest_core

    def test_project_repair_preserves_files_missing_only_from_package_disk(self):
        from installer import adapter_transaction as tx
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        package = self._build_installed_package(tmp / "versions/v1/core")
        project = tmp / "project"
        project.mkdir()
        tx.run_project(project, "install", {"aside"}, repo_root=package)
        name = "task-router/references/context-selection.md"
        installed = project / ".agents/skills" / name
        before = installed.read_bytes()
        (package / name).unlink()
        for action in ("repair", "update"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                tx.run_project(project, action, {"aside"}, repo_root=package)
            self.assertEqual(installed.read_bytes(), before)

    def test_installed_package_without_git_runs_all_six_project_actions(self):
        from installer import adapter_transaction

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        pkg_core = self._build_installed_package(tmp / "versions" / "v1" / "core", with_version_json=True)
        project = tmp / "my-project"
        project.mkdir()

        def forbid_git(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", ())
            if cmd and str(cmd[0]) == "git":
                raise AssertionError(f"git must not be invoked on installed package: {cmd}")
            return subprocess.run(*args, **kwargs)

        with mock.patch.object(adapter_transaction.subprocess, "run", side_effect=forbid_git):
            hosts = {"antigravity", "aside"}
            adapter_transaction.run_project(project, "install", hosts, repo_root=pkg_core)
            self.assertTrue((project / "AGENTS.md").is_file())
            self.assertTrue((project / ".agents/ghost-alice/manifest.json").is_file())
            self.assertTrue((project / ".agents/ghost-alice/common-governance.md").is_file())
            self.assertTrue((project / ".agents/ghost-alice/aside_sync.py").is_file())
            router = project / ".agents/skills/task-router/SKILL.md"
            self.assertTrue(router.is_file())

            adapter_transaction.run_project(project, "status", hosts, repo_root=pkg_core)
            adapter_transaction.run_project(project, "doctor", hosts, repo_root=pkg_core)
            adapter_transaction.run_project(project, "update", hosts, repo_root=pkg_core)

            router.unlink()
            adapter_transaction.run_project(project, "repair", hosts, repo_root=pkg_core)
            self.assertTrue(router.is_file())

            adapter_transaction.run_project(project, "uninstall", hosts, repo_root=pkg_core)
            self.assertFalse((project / "AGENTS.md").exists())
            self.assertFalse((project / ".agents/ghost-alice").exists())

        # Also verify the installed CLI entry point (`cli.py project ...`) succeeds for all 6 actions without `.git`.
        cli_project = tmp / "cli-project"
        cli_project.mkdir()
        cli_home = tmp / "cli-home"
        cli_home.mkdir()
        cli_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("GHOST_ALICE_")
        }
        cli_env.update(HOME=str(cli_home), USERPROFILE=str(cli_home))
        cli_entry = pkg_core / "_shared" / "installer" / "cli.py"
        for action in ("install", "status", "doctor", "update", "repair", "uninstall"):
            if action == "repair":
                (cli_project / ".agents/skills/task-router/SKILL.md").unlink()
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(cli_entry),
                    "project",
                    action,
                    "antigravity",
                    "aside",
                    *(["--observe"] if action == "install" else []),
                    "--project",
                    str(cli_project),
                ],
                cwd=tmp,
                env=cli_env,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"cli project {action} failed:\n{proc.stdout}\n{proc.stderr}")
            if action == "install":
                observer = cli_project / ".agents/ghost-alice/observe.py"
                self.assertTrue((cli_project / ".agents/skills/_shared/antigravity_observation.py").is_file())
                observed = subprocess.run(
                    [sys.executable, "-I", "-B", "-X", "utf8", str(observer)],
                    cwd=tmp, env=cli_env, capture_output=True, timeout=10,
                    input=b'{"hookEventName":"PostInvocation","invocationNum":3,"lastUserInput":"private"}',
                )
                self.assertEqual(observed.returncode, 0, observed.stderr)
                self.assertEqual(observed.stdout.strip(), b"{}")
                sample = observer.parent / "observations/PostInvocation.json"
                self.assertEqual(sample.read_bytes(), b'{"event": "PostInvocation", "invocation": 3}\n')
        self.assertFalse((cli_project / "AGENTS.md").exists())
        self.assertFalse((cli_project / ".agents/ghost-alice").exists())

        # Also verify a non-git copied core directory without version.json enumerates cleanly without git.
        plain_core = self._build_installed_package(tmp / "plain-core", with_version_json=False)
        with mock.patch.object(adapter_transaction.subprocess, "run", side_effect=forbid_git):
            files = adapter_transaction.payload(repo_root=plain_core)
        self.assertIn(".agents/skills/task-router/SKILL.md", files)
        self.assertIn(adapter_transaction.COMMON, files)

    def test_load_project_manifest_handles_retired_safe_files_and_rejects_unsafe(self):
        from installer import adapter_transaction

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = tmp / "proj"
        project.mkdir()

        adapter_transaction.run_project(project, "install", {"aside"})
        manifest_path = project / ".agents/ghost-alice/manifest.json"
        retired_rel = ".agents/skills/retired-legacy-skill/SKILL.md"
        retired_file = project / retired_rel
        retired_file.parent.mkdir(parents=True, exist_ok=True)
        retired_bytes = b"# retired skill\n"
        retired_file.write_bytes(retired_bytes)

        data = json.loads(manifest_path.read_bytes())
        data["files"][retired_rel] = adapter_transaction.digest(retired_bytes)
        data["created_dirs"] = sorted(set(data["created_dirs"]) | {".agents/skills/retired-legacy-skill"})
        manifest_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        # Forward-compatible update cleans up the retired file instead of failing manifest validation.
        adapter_transaction.run_project(project, "update", {"aside"})
        self.assertFalse(retired_file.exists())

        # Forward-compatible uninstall also cleans up a retired managed file under .agents/ghost-alice/.
        retired_private_rel = ".agents/ghost-alice/retired_helper.py"
        retired_private = project / retired_private_rel
        retired_private_bytes = b"# retired private helper\n"
        retired_private.write_bytes(retired_private_bytes)
        data2 = json.loads(manifest_path.read_bytes())
        data2["files"][retired_private_rel] = adapter_transaction.digest(retired_private_bytes)
        manifest_path.write_text(json.dumps(data2, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        # Unsafe paths in manifest files must still be strictly rejected.
        sources = adapter_transaction.payload()
        for unsafe_rel in ("../../outside", ".agents/hooks.json", "AGENTS.md", ".agents/ghost-alice/manifest.json"):
            with self.subTest(path=unsafe_rel):
                bad = json.loads(manifest_path.read_bytes())
                bad["files"][unsafe_rel] = "a" * 64
                with self.assertRaisesRegex(ValueError, "Invalid or incompatible"):
                    adapter_transaction.load_project_manifest(json.dumps(bad).encode("utf-8"), sources)

        adapter_transaction.run_project(project, "uninstall", {"aside"})
        self.assertFalse(retired_private.exists())
        self.assertFalse(manifest_path.exists())


if __name__ == "__main__":
    unittest.main()

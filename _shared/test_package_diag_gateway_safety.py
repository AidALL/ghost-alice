"""Isolated regression tests for saved package integrity, explicit diagnostics/update contracts,
and pre-stop Gateway interpreter verification.
"""
from __future__ import annotations

import contextlib
from contextlib import closing
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest import mock

SHARED = Path(__file__).resolve().parent
REPO_ROOT = SHARED.parent
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import context_gateway_install as gateway_install  # noqa: E402
import gateway_testing  # noqa: E402
import install_transaction  # noqa: E402
import installed_payload  # noqa: E402
import runtime_resolver  # noqa: E402
from context_gateway_model import GatewayBlocked  # noqa: E402
from installer import (  # noqa: E402
    adapter_install,
    adapter_transaction,
    cli,
    diagnostics,
    gateway_participant,
    locations,
    source,
)
from installer_testing import installer_env, installer_observations, quiet  # noqa: E402
from symlink_testing import fixture_symlink  # noqa: E402

ASIDE_VALID_SCHEMA = """
CREATE TABLE projects(id TEXT, workspace_path TEXT);
CREATE TABLE sessions(id TEXT, project_id TEXT, cwd TEXT, trigger TEXT,
    parent_id TEXT, branched_from TEXT, detached_from_project INT,
    incognito INT, ephemeral INT, created_at INT);
CREATE TABLE session_turns(id INT, session_id TEXT, turn_id TEXT,
    user_message TEXT, final_assistant_message TEXT, finished_at INT,
    aborted_at INT, resume_attempts INT, steering_messages TEXT);
"""


class SavedPackageIntegrityRegressionTests(unittest.TestCase):
    """Saved packages must verify catalog completeness so missing package files are never treated as retired."""

    def setUp(self):
        # Keep every catalog member in the fixture even under a deep CI temp
        # directory on Windows hosts without the optional long-path policy.
        parent = Path(tempfile.gettempdir()).resolve()
        if os.name == "nt" and not parent.drive.startswith("\\\\"):
            parent = Path("\\\\?\\" + str(parent))
        tmp = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))
        quiet(self.home)

    def _create_saved_version_package(self) -> tuple[Path, Path]:
        from installer import selection

        staging_core = self.root / "stage-core"
        staging_core.mkdir(parents=True)
        ignore = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "tests", "test_*")
        for rel in (*selection.ALL_SKILLS, "_shared", "platforms", "skill-catalog"):
            src = REPO_ROOT / rel
            if src.is_dir():
                shutil.copytree(src, staging_core / rel, ignore=ignore)
        shutil.copyfile(REPO_ROOT / "VERSION", staging_core / "VERSION")

        files_map: dict[str, str] = {}
        for item in sorted(staging_core.rglob("*")):
            if item.is_file():
                rel_posix = "core/" + item.relative_to(staging_core).as_posix()
                files_map[rel_posix] = install_transaction._file_hash(item)
        version_digest = source._version_hash(files_map)
        folder = self.home / ".ghost-alice" / "versions" / version_digest
        core = folder / "core"
        folder.mkdir(parents=True)
        staging_core.rename(core)
        (folder / "version.json").write_text(
            json.dumps({"files": files_map, "sources": ["core"], "status": "successful"}, sort_keys=True),
            encoding="utf-8",
        )
        return folder, core

    def test_saved_package_missing_or_tampered_file_refuses_enumeration_and_preserves_project_copy(self):
        folder, core = self._create_saved_version_package()
        project = self.root / "demo-project"
        project.mkdir()

        # Healthy saved package installs cleanly into project.
        self.assertTrue(source.saved_package(core))
        listed = source.verified_saved_package_files(core)
        self.assertIn("task-router/references/context-selection.md", listed)
        adapter_transaction.run_project(project, "install", {"aside"}, repo_root=core)

        project_copy = project / ".agents/skills/task-router/references/context-selection.md"
        self.assertTrue(project_copy.is_file())
        original_bytes = project_copy.read_bytes()

        # Simulate disk corruption in saved package: remove one cataloged reference file.
        pkg_file = core / "task-router/references/context-selection.md"
        saved_pkg_bytes = pkg_file.read_bytes()
        pkg_file.unlink()

        with self.assertRaisesRegex(ValueError, "Preserved source version is incomplete"):
            source._version_source_files(core)
        with self.assertRaisesRegex(ValueError, "Preserved source version is incomplete"):
            source.verified_saved_package_files(core)

        # Neither project update nor repair may treat the missing package file as retired and delete the project copy.
        for action in ("update", "repair", "doctor"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(ValueError, "Preserved source version is incomplete"):
                    adapter_transaction.run_project(project, action, {"aside"}, repo_root=core)
                self.assertTrue(project_copy.is_file())
                self.assertEqual(project_copy.read_bytes(), original_bytes)

        # Simulate silent byte tampering of a cataloged package file -> also refused.
        pkg_file.write_bytes(saved_pkg_bytes + b"\n# corrupted\n")
        with self.assertRaisesRegex(ValueError, "Preserved source version has changed"):
            source._version_source_files(core)
        with self.assertRaisesRegex(ValueError, "Preserved source version has changed"):
            adapter_transaction.run_project(project, "update", {"aside"}, repo_root=core)
        self.assertEqual(project_copy.read_bytes(), original_bytes)

    def test_standalone_version_json_package_refuses_missing_declared_file(self):
        standalone = self.root / "extracted" / "core"
        (standalone / "task-router").mkdir(parents=True)
        present = standalone / "task-router" / "SKILL.md"
        present.write_text("# skill\n", encoding="utf-8")
        real_digest = install_transaction._file_hash(present)
        (standalone.parent / "version.json").write_text(
            json.dumps(
                {
                    "files": {
                        "core/task-router/SKILL.md": real_digest,
                        "core/task-router/references/missing.md": "1" * 64,
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "Preserved source version is incomplete"):
            source.verified_saved_package_files(standalone)

        # Also verify silent byte tampering is caught when all declared files exist.
        (standalone / "task-router" / "references").mkdir(parents=True)
        missing_file = standalone / "task-router" / "references" / "missing.md"
        missing_file.write_text("# ref\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Preserved source version has changed"):
            source.verified_saved_package_files(standalone)

    def test_extracted_catalog_requires_digest_and_core_entries(self):
        core = self.root / "standalone" / "core"
        core.mkdir(parents=True)
        (core / "VERSION").write_bytes(b"0.9.0")
        for file_map in ({"core/VERSION": "invalid"}, {"addons/VERSION": "0" * 64}):
            with self.subTest(files=file_map):
                (core.parent / "version.json").write_text(json.dumps({"files": file_map}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    source.verified_saved_package_files(core)

    def test_saved_package_rejects_windows_backslash_and_reparse_point_entries(self):
        standalone = self.root / "win-extracted" / "core"
        (standalone / "task-router").mkdir(parents=True)
        present = standalone / "task-router" / "SKILL.md"
        present.write_text("# skill\n", encoding="utf-8")
        real_digest = install_transaction._file_hash(present)

        # Windows backslash entry inside version.json must be rejected on every OS.
        (standalone.parent / "version.json").write_text(
            json.dumps({"files": {r"core\task-router\SKILL.md": real_digest}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "Invalid preserved source entry"):
            source.verified_saved_package_files(standalone)

        # Valid POSIX catalog with a simulated Windows FILE_ATTRIBUTE_REPARSE_POINT on a parent dir or leaf file.
        (standalone.parent / "version.json").write_text(
            json.dumps({"files": {"core/task-router/SKILL.md": real_digest}}),
            encoding="utf-8",
        )
        self.assertEqual(source.verified_saved_package_files(standalone), ["task-router/SKILL.md"])

        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        real_lstat = Path.lstat

        class FakeReparseStat:
            def __init__(self, base):
                self.st_mode = base.st_mode
                self.st_file_attributes = reparse_flag

        for flagged in (standalone / "task-router", present, standalone.parent / "version.json"):
            with self.subTest(flagged=flagged.name):
                def fake_lstat(path_self, *, _target=flagged):
                    info = real_lstat(path_self)
                    if path_self == _target:
                        return FakeReparseStat(info)
                    return info

                with mock.patch.object(Path, "lstat", fake_lstat), mock.patch.object(
                    source.stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, create=True
                ):
                    with self.assertRaisesRegex(ValueError, "has changed or is a link"):
                        source.verified_saved_package_files(standalone)


class ExplicitDiagnosticsAndUpdateSelectionTests(unittest.TestCase):
    """Explicit update snapshot reuse, explicit Aside doctor schema check, and Antigravity JSON null rejection."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))
        self.enterContext(installer_observations())
        quiet(self.home)

    def _write_aside_db(self, schema_sql: str) -> Path:
        db_path = self.home / ".aside" / "u" / "0" / "state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(schema_sql)
        return db_path

    def test_reinstall_selection_honors_caller_captured_managed_adapters_snapshot(self):
        # Caller captures initial managed adapters once; subsequent manifest changes cannot skew selection.
        self.assertEqual(
            source.reinstall_selection(None, core=({}, {}), platform="aside", managed_adapters=("aside",)),
            {"aside": []},
        )
        with self.assertRaisesRegex(ValueError, "no installed aside adapter"):
            source.reinstall_selection(None, core=({}, {}), platform="aside", managed_adapters=())

    def test_explicit_aside_doctor_verifies_state_db_schema_and_fails_on_incompatible_schema(self):
        db_path = self._write_aside_db(ASIDE_VALID_SCHEMA)
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("aside",))

        ctx = cli.build_context(cli.parse_options(["--platform", "aside", "--doctor"]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc_ok = diagnostics.run_doctor(ctx)
        self.assertEqual(rc_ok, 0, buf.getvalue())

        # Replace state.db with an incompatible schema lacking required Aside columns.
        db_path.unlink()
        self._write_aside_db("CREATE TABLE unrelated_table(id INT);")

        bad_summary = diagnostics.inspect_aside_host(self.home, check_schema=True)
        self.assertIs(bad_summary["schema_valid"], False)
        self.assertTrue(bad_summary["schema_errors"])

        buf_bad = io.StringIO()
        with contextlib.redirect_stdout(buf_bad), contextlib.redirect_stderr(buf_bad):
            rc_bad = diagnostics.run_doctor(ctx)
        self.assertEqual(rc_bad, 1, buf_bad.getvalue())
        self.assertIn("schema check failed", buf_bad.getvalue())

    def test_windows_aside_doctor_checks_external_startup_cmd_and_schema(self):
        db_path = self._write_aside_db(ASIDE_VALID_SCHEMA)
        external_startup = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="win-startup-"))).resolve()
        known_startup = lambda: external_startup
        adapter_install.sync(
            "install",
            home=self.home,
            platform="win32",
            start=False,
            target_hosts=("aside",),
            known_folder_fn=known_startup,
        )
        cmd_file = external_startup / "Ghost-ALICE Aside 0.cmd"
        self.assertTrue(cmd_file.is_file())

        class IdleWatcher:
            def observe_running(self, profile, lifetime_file, token, script):
                return False

        ok_summary = diagnostics.inspect_aside_host(
            self.home,
            platform="win32",
            watcher_effects=IdleWatcher(),
            check_schema=True,
            known_folder_fn=known_startup,
        )
        self.assertEqual(ok_summary["installed"], "verified")
        self.assertEqual(ok_summary["configured"], "verified")
        self.assertIs(ok_summary["schema_valid"], True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            self.assertEqual(diagnostics._emit_aside_report(ok_summary, strict=True), 0)

        # Removing the Windows Startup .cmd entry must mark configured partial and fail strict doctor.
        cmd_file.unlink()
        missing_cmd = diagnostics.inspect_aside_host(
            self.home,
            platform="win32",
            watcher_effects=IdleWatcher(),
            check_schema=True,
            known_folder_fn=known_startup,
        )
        self.assertEqual(missing_cmd["configured"], "partial")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(diagnostics._emit_aside_report(missing_cmd, strict=True), 1)

        # Restoring .cmd but breaking state.db schema must fail strict Windows Aside doctor too.
        cmd_file.write_text("@echo off\r\n", encoding="utf-8")
        db_path.unlink()
        self._write_aside_db("CREATE TABLE incompatible_win(id INT);")
        bad_schema = diagnostics.inspect_aside_host(
            self.home,
            platform="win32",
            watcher_effects=IdleWatcher(),
            check_schema=True,
            known_folder_fn=known_startup,
        )
        self.assertIs(bad_schema["schema_valid"], False)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(diagnostics._emit_aside_report(bad_schema, strict=True), 1)

    @unittest.skipUnless(os.name == "nt", "Windows pins NTFS directory handles")
    def test_windows_external_startup_cannot_be_swapped_before_write_or_rollback(self):
        root = self.home.parent / (self.home.name + "-startup")
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root.mkdir()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        cmd = root / "Ghost-ALICE Aside 0.cmd"
        cmd.write_bytes(b"original")
        other = outside / cmd.name
        other.write_bytes(b"external")
        second = self.home / "manifest"
        attempts = []

        def write(path, data):
            with self.assertRaises(PermissionError):
                root.rename(root.with_name(root.name + "-moved"))
            attempts.append(path)
            if path == second:
                raise OSError("second write refused")
            adapter_transaction.write(path, data)

        with self.assertRaisesRegex(OSError, "second write refused"):
            adapter_transaction.apply(self.home, {cmd: (b"original", b"new"), second: (None, b"data")},
                                      set(), path_roots={cmd: root}, write_fn=write)
        self.assertEqual(attempts, [cmd, second, cmd])
        self.assertEqual(cmd.read_bytes(), b"original")
        self.assertEqual(other.read_bytes(), b"external")
        self.assertEqual(list(root.iterdir()), [cmd])

    def test_missing_plugin_validator_never_reports_verified(self):
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("antigravity",))
        with mock.patch.object(diagnostics, "_load_antigravity_plugin_module", return_value=None):
            summary = diagnostics.inspect_antigravity_host(self.home)
        self.assertTrue(summary["plugin"]["files_present"])
        self.assertFalse(summary["plugin"]["structure_valid"])
        self.assertEqual(summary["installed"], "partial")

    def test_antigravity_doctor_rejects_json_null_in_plugin_json_and_hooks_json(self):
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        config_json = self.home / ".gemini" / "config" / "config.json"
        config_json.parent.mkdir(parents=True, exist_ok=True)
        original_config = b'{"plugins": {}}\n'
        config_json.write_bytes(original_config)
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("antigravity",))

        plugin_root = locations.antigravity_plugin_dir(self.home)
        for target_name in ("plugin.json", "hooks.json"):
            target_path = plugin_root / target_name
            saved = target_path.read_bytes()
            try:
                target_path.write_text("null\n", encoding="utf-8")
                summary = diagnostics.inspect_antigravity_host(self.home, check_agy=False)
                self.assertFalse(summary["plugin"]["structure_valid"], f"{target_name}=null must fail validation")
                self.assertIn(f"{target_name}:not_object", summary["plugin"]["structure_errors"])
                self.assertEqual(summary["installed"], "partial")

                ctx = cli.build_context(cli.parse_options(["--platform", "antigravity", "--doctor"]))
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = diagnostics.run_doctor(ctx)
                self.assertEqual(rc, 1, buf.getvalue())
                self.assertEqual(config_json.read_bytes(), original_config)
            finally:
                target_path.write_bytes(saved)


class GatewayPreStopInterpreterVerificationTests(unittest.TestCase):
    """Running Gateway service must verify interpreter capability in before_publish before calling stop()."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.reg = gateway_testing.registered_home(self, self.root)
        self.enterContext(
            mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)})
        )
        self.enterContext(mock.patch.object(gateway_install.Path, "home", return_value=self.root))
        self.source = self.root / "src"
        shutil.copytree(self.reg.runtime_root, self.source)
        (self.source / "_shared" / "context_gateway.py").write_text("updated context_gateway.py\n", encoding="utf-8")
        (self.source / gateway_testing.COMPANION).write_text("updated companion\n", encoding="utf-8")
        self.original = {
            p.relative_to(self.reg.runtime_root): p.read_bytes()
            for p in self.reg.runtime_root.rglob("*")
            if p.is_file()
        }

    def _runtime_request(self) -> dict:
        return {
            "schema_version": 1,
            "host": "claude",
            "ghost_root": str(self.reg.ghost),
            "installer": {"commit": "c0ffee", "schema_version": 1},
            "source": {"root": str(self.source), "commit": "c0ffee", "dirty": "clean", "hooks_path": "hooks"},
            "targets": [
                {
                    "name": "_shared",
                    "kind": "runtime",
                    "provider": "core",
                    "source": str(self.source / "_shared"),
                    "source_commit": "c0ffee",
                    "dest": str(self.reg.shared),
                    "mode": "copy",
                },
                {
                    "name": gateway_testing.COMPANION,
                    "kind": "runtime",
                    "provider": "core",
                    "source": str(self.source / gateway_testing.COMPANION),
                    "source_commit": "c0ffee",
                    "dest": str(self.reg.companion),
                    "mode": "copy",
                },
            ],
        }

    def _runtime_files(self) -> dict[Path, bytes]:
        return {
            p.relative_to(self.reg.runtime_root): p.read_bytes()
            for p in self.reg.runtime_root.rglob("*")
            if p.is_file()
        }

    def _repoint_direct_plist_interpreter(self, new_exe: str) -> None:
        plist = plistlib.loads(self.reg.agent.read_bytes())
        plist["ProgramArguments"][0] = new_exe
        self.reg.agent.write_bytes(plistlib.dumps(plist))
        installed_payload.update(self.reg.ghost, {"service": gateway_testing.service_section(self.reg)})

    def test_running_direct_gateway_with_missing_python_blocks_before_stop(self):
        missing_py = str(self.root / "deleted-python" / "python3.14")
        self._repoint_direct_plist_interpreter(missing_py)
        effects = gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="darwin"
        )

        with self.assertRaises(install_transaction.InstallTransactionError) as failed:
            install_transaction.publish(self._runtime_request(), [participant])

        self.assertEqual(failed.exception.exit_code, 2)
        self.assertEqual(effects.service_calls(), [], "before_publish must not stop a live service when Python is gone")
        self.assertTrue(effects.running)
        self.assertEqual(self._runtime_files(), self.original)

    @unittest.skipUnless(os.name == "posix", "POSIX launcher permissions and executable scripts")
    def test_running_named_launcher_gateway_with_incompatible_python_blocks_before_stop(self):
        # Upgrade to a real named v2 launcher first, then break the launcher target.
        setup_effects = gateway_testing.FakeEffects(self.root, running=False, agent=self.reg.agent)
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(
            gateway_install, "_effects", return_value=setup_effects
        ), mock.patch.object(gateway_install, "_require_gateway_runtime", return_value=None):
            res = gateway_install.install_launcher(apply_changes=True)
        self.assertEqual(res["status"], "installed")

        # Point the named launcher at a fake interpreter failing Gateway capability probe.
        bad_py = self.root / "bad-python313"
        bad_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        bad_py.chmod(stat.S_IRWXU)
        launcher = self.reg.state_dir / "Ghost-ALICE Context Gateway"
        launcher_bytes = f'#!/bin/sh\nexec "{bad_py}" "$@"\n'.encode("utf-8")
        launcher.write_bytes(launcher_bytes)
        launcher.chmod(0o700)
        state = json.loads(self.reg.state_path.read_bytes())
        state["launcher_digest"] = gateway_testing.digest(launcher_bytes)
        self.reg.state_path.write_bytes(json.dumps(state, indent=2).encode("utf-8"))
        installed_payload.update(self.reg.ghost, {"service": gateway_testing.service_section(self.reg)})

        effects = gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="darwin"
        )
        with self.assertRaises(install_transaction.InstallTransactionError) as failed:
            install_transaction.publish(self._runtime_request(), [participant])

        self.assertEqual(failed.exception.exit_code, 2)
        self.assertEqual(effects.service_calls(), [], "before_publish must never stop live named launcher on bad Python")
        self.assertTrue(effects.running)
        self.assertEqual(self._runtime_files(), self.original)

    @unittest.skipUnless(os.name == "posix", "POSIX symlink test")
    def test_running_linked_state_gateway_with_missing_python_blocks_before_stop(self):
        missing_py = str(self.root / "gone-python314")
        self._repoint_direct_plist_interpreter(missing_py)
        target = self.reg.state_path.rename(self.root / "linked-state.json")
        fixture_symlink(self.reg.state_path, target)

        effects = gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="darwin"
        )
        with self.assertRaises(install_transaction.InstallTransactionError) as failed:
            install_transaction.publish(self._runtime_request(), [participant])

        self.assertEqual(failed.exception.exit_code, 2)
        self.assertEqual(effects.service_calls(), [])
        self.assertTrue(effects.running)
        self.assertEqual(self._runtime_files(), self.original)

    def test_stopped_gateway_with_missing_python_does_not_block_core_publish_and_keeps_launcher_blocked(self):
        missing_py = str(self.root / "missing-stopped-python314")
        self._repoint_direct_plist_interpreter(missing_py)
        effects = gateway_testing.FakeEffects(self.root, running=False, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="darwin"
        )

        # Stopped gateway needs no stop/start, so Core publish succeeds without service effects.
        install_transaction.publish(self._runtime_request(), [participant])
        self.assertEqual(effects.service_calls(), [])
        self.assertFalse(effects.running)

        # Separately, launcher upgrade still refuses migration with GatewayBlocked.
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(
            gateway_install, "_effects", return_value=effects
        ):
            with self.assertRaises(GatewayBlocked):
                gateway_install.install_launcher(apply_changes=True)

    def test_windows_gateway_participant_blocks_without_stop_when_service_present(self):
        effects = gateway_testing.FakeEffects(self.root, running=True, agent=self.reg.agent)
        participant = gateway_participant.GatewayParticipant(
            self.reg.ghost, self.reg.service(), effects=effects, platform="win32"
        )
        with self.assertRaises(install_transaction.InstallTransactionError) as failed:
            install_transaction.publish(self._runtime_request(), [participant])
        self.assertEqual(failed.exception.exit_code, 2)
        self.assertEqual(effects.service_calls(), [])
        self.assertTrue(effects.running)
        self.assertEqual(self._runtime_files(), self.original)


if __name__ == "__main__":
    unittest.main()

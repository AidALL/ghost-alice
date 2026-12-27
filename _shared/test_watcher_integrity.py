"""Regression coverage for watcher attribution, publication and readiness."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_transaction
import ledger_access
from installer import adapter_install, adapter_platform, aside_participant as aside, hosts
from installer import cli, runner, source
from installer.adapter_model import READER
from installer.runner import ToolResult
from installer_testing import installer_env
from test_aside_srp_and_participant import FakeAsideEffects
from test_install_transaction_publish import PublishCase


class WatcherIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="watcher home "))).resolve()
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))
        self.enterContext(mock.patch.object(cli.report, "_state", cli.report.OutputState()))
        self.enterContext(mock.patch.object(os, "getuid", return_value=101, create=True))
        self.ghost = self.home / ".ghost-alice"
        self.script = self.home / READER
        self.lifetime = self.ghost / "adapters/aside-0.enabled"
        self.db = self.home / ".aside/u/0/state.db"
        self.db.parent.mkdir(parents=True)
        self.enterContext(mock.patch.object(adapter_install, "_runtime_files", return_value={
            READER: b"reader", ".ghost-alice/adapters/common-governance.md": b"common",
        }))
        adapter_install.sync("install", home=self.home)
        self.part, = aside.participants(self.ghost)
        self.token = self.part.token
        self.effects = self.part.effects
        self.argv = [sys.executable, "-I", "-B", "-X", "utf8", str(self.script),
                     "--profile", "0", "--watch-profile", "--lifetime-file", str(self.lifetime),
                     "--lifetime-id", self.token]

    def test_unrelated_repository_suffix_cannot_authorize_termination(self):
        foreign = self.home / "other/platforms/antigravity/intent.py"
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(b"unrelated")
        argv = [sys.executable, "-I", "-B", "-X", "utf8", str(foreign), "--global"]
        with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, "311 1 python3\n")), \
                mock.patch.object(hosts, "_process_argv", return_value=argv):
            result = hosts.observe_writers(["antigravity"], platform="linux")["antigravity"]
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.pids, ())

    def test_posix_reads_kernel_argv_including_spaces_and_rejects_ambiguous_arguments(self):
        proc = subprocess.CompletedProcess([], 0, "311 " + " ".join(self.argv), "")
        with mock.patch.object(aside.subprocess, "run", return_value=proc), \
                mock.patch.object(hosts, "_process_argv", return_value=self.argv) as argv:
            self.assertEqual(aside._posix_watcher_pids("0", self.lifetime, self.script, token=self.token), [311])
            argv.side_effect = PermissionError("cannot read argv")
            with self.assertRaises(aside.AsideServiceError):
                aside._posix_watcher_pids("0", self.lifetime, self.script, token=self.token)

    def test_darwin_argv_race_requires_proof_the_pid_exited(self):
        proc = subprocess.CompletedProcess([], 0, "311 " + " ".join(self.argv), "")
        with mock.patch.object(aside.subprocess, "run", return_value=proc), \
                mock.patch.object(aside.sys, "platform", "darwin"), \
                mock.patch.object(hosts, "_process_argv", side_effect=OSError(errno.EINVAL, "unavailable")), \
                mock.patch.object(aside.os, "kill", side_effect=ProcessLookupError) as check:
            self.assertEqual(aside._posix_watcher_pids("0", self.lifetime, self.script, token=self.token), [])
            check.assert_called_once_with(311, 0)
            for side_effect in (None, PermissionError("denied")):
                check.side_effect = side_effect
                with self.assertRaises(aside.AsideServiceError):
                    aside._posix_watcher_pids("0", self.lifetime, self.script, token=self.token)

    def test_unregistered_or_wrong_instance_cannot_be_excluded(self):
        self.lifetime.with_suffix(".ready").write_text(json.dumps(dict(
            pid=311, lifetime_id=self.token, ledger_root=str(self.ghost / "session-intent"), generation=None)))
        with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, "311 1 python3\n")), \
                mock.patch.object(hosts, "_process_argv", return_value=self.argv):
            def observed(**kwargs):
                return hosts.observe_writers(["aside"], platform="linux", exclude_managed_watchers=True,
                                             **kwargs)["aside"].state
            self.assertEqual(observed(), "running")
            self.assertEqual(observed(managed_watchers=[self.part]), "absent")
            self.part.pid = 312
            self.assertEqual(observed(managed_watchers=[self.part]), "running")
            self.part.pid = 311
            self.argv[-1] = "different"
            self.assertEqual(observed(managed_watchers=[self.part]), "running")

    def test_windows_install_hands_only_the_acknowledged_watcher_to_its_participant(self):
        ready = self.lifetime.with_suffix(".ready")
        ack = dict(pid=311, lifetime_id=self.token, ledger_root=str(self.ghost / "session-intent"), generation=None)
        row = dict(ProcessId=311, ParentProcessId=1, SessionId=1, CurrentSessionId=1, MainWindowHandle=0,
                   StartTime=1234, Name="python.exe", ExecutablePath=sys.executable,
                   CommandLine=subprocess.list2cmdline(self.argv))
        self.enterContext(mock.patch.object(hosts, "sys", SimpleNamespace(platform="win32")))
        inventory = self.enterContext(mock.patch.object(hosts, "_windows_process_rows", return_value=[row]))
        terminate = self.enterContext(mock.patch.object(hosts, "request_writer_termination"))

        def allowed():
            return cli.confirm_host_shutdown(["aside"], interactive=False)

        self.assertFalse(allowed())
        inventory.return_value = [{**row, "MainWindowHandle": 100}]
        with mock.patch.object(cli.terminal, "read_answer", return_value="n") as answer:
            self.assertFalse(cli.confirm_host_shutdown(["aside"], interactive=True))
            self.assertEqual(answer.call_args.args[0], cli.report.message("shutdown_retry"))
        inventory.return_value = [row]
        for mismatch in (dict(pid=312), dict(lifetime_id="stale"), dict(ledger_root=str(self.home / "other")),
                         dict(generation=" "), dict(generation=1)):
            with self.subTest(ack=mismatch):
                ready.write_text(json.dumps({**ack, **mismatch}))
                self.assertFalse(allowed())
        ready.write_text(json.dumps(ack))
        self.assertTrue(allowed())
        for mismatch in (dict(ProcessId=312), dict(SessionId=2), dict(SessionId=None), dict(CurrentSessionId=None),
                         dict(ExecutablePath=str(self.home / "foreign.exe"), Name="foreign.exe"),
                         dict(ExecutablePath=str(self.home / "other" / "python.exe")), dict(ExecutablePath=None)):
            with self.subTest(process=mismatch):
                inventory.return_value = [{**row, **mismatch}]
                self.assertFalse(allowed())
        for index, value in ((0, str(self.home / "python.exe")), (5, str(self.home / "other" / "aside_sync.py")),
                             (7, "1"), (10, str(self.home / "foreign.enabled")), (12, "different")):
            with self.subTest(argument=index):
                argv = self.argv.copy()
                argv[index] = value
                inventory.return_value = [{**row, "CommandLine": subprocess.list2cmdline(argv)}]
                self.assertFalse(allowed())
        inventory.return_value = [row, {**row, "ProcessId": 312}]
        self.assertFalse(allowed())
        inventory.return_value = [row]
        self.lifetime.write_text("pending:" + self.token)
        self.assertFalse(allowed())
        self.lifetime.write_text(self.token)
        self.script.write_bytes(b"replacement")
        self.assertFalse(allowed())
        terminate.assert_not_called()

    def test_staged_watcher_cannot_write_until_acknowledging_destination_and_generation(self):
        self.db.touch()
        ledger_access.write_migration_barrier(self.ghost, source_root=self.home / "old",
            destination_root=self.ghost / "session-intent", generation="generation 1", participants=["aside:0"])
        with mock.patch.object(adapter_platform, "start_watcher", return_value=311), \
                mock.patch.object(adapter_platform, "check_profile"), \
                mock.patch.object(self.effects, "_pids", return_value=[311]):
            self.effects.start(self.home, "0", self.token, self.script, self.lifetime)
            self.assertEqual(self.lifetime.read_text(), "pending:" + self.token)
            def ready():
                return self.effects.confirm_ready(self.home, "0", 311, self.script, self.lifetime, self.token)
            ack = dict(pid=311, lifetime_id=self.token, ledger_root=str(self.ghost / "session-intent"),
                       generation="generation 1")
            for mismatch in (dict(ledger_root=str(self.home / "old")), dict(generation="other"), dict(pid=312)):
                self.lifetime.with_suffix(".ready").write_text(json.dumps({**ack, **mismatch}))
                self.assertFalse(ready())
            self.lifetime.with_suffix(".ready").write_text(json.dumps(ack))
            self.assertTrue(ready())
            with self.assertRaises(aside.AsideServiceError):
                self.effects.enable_writes(self.ghost, "0", self.lifetime, self.token)
            ledger_access.clear_migration_barrier(self.ghost, generation="generation 1")
            self.lifetime.with_suffix(".ready").write_text(json.dumps({**ack, "generation": "other"}))
            with self.assertRaises(aside.AsideServiceError):
                self.effects.enable_writes(self.ghost, "0", self.lifetime, self.token)
            self.lifetime.with_suffix(".ready").write_text(json.dumps(ack))
            self.effects.enable_writes(self.ghost, "0", self.lifetime, self.token)
            self.assertEqual(self.lifetime.read_text(), self.token)

    def test_live_pid_without_database_is_not_ready(self):
        with mock.patch.object(self.effects, "_pids", return_value=[311]):
            self.assertFalse(self.effects.confirm_ready(self.home, "0", 311, self.script, self.lifetime, self.token))

    def test_invalid_plan_never_retires_live_token(self):
        self.script.write_bytes(b"changed by owner")
        with mock.patch.object(aside.DefaultAsideWatcherEffects, "observe_running", side_effect=[True, False, False]):
            with self.assertRaisesRegex(ValueError, "Edited or unowned"):
                adapter_install.sync("repair", home=self.home, start=True)
        self.assertTrue(self.lifetime.is_file())
        self.assertEqual(self.lifetime.read_text(), self.token)

    def test_incompatible_schema_does_not_launch_an_unverified_reader(self):
        with mock.patch.object(aside.DefaultAsideWatcherEffects, "observe_running", return_value=False), \
                mock.patch.object(adapter_platform, "check_profile", side_effect=ValueError("bad schema")), \
                mock.patch.object(adapter_platform, "start_watcher", return_value=311) as started:
            with self.assertRaisesRegex(ValueError, "bad schema"):
                adapter_install.sync("repair", home=self.home, start=True)
        started.assert_not_called()
        self.assertEqual(self.lifetime.read_text(), self.token)

    def test_second_stop_failure_restores_first_watcher(self):
        (self.home / ".aside/u/1").mkdir()
        adapter_install.sync("install", home=self.home)
        first, second = aside.participants(self.ghost)
        first.effects = FakeAsideEffects()
        second.effects = FakeAsideEffects(fail_stop=True)
        with mock.patch.object(aside, "participants", return_value=[first, second]):
            with self.assertRaises(aside.AsideServiceError):
                adapter_install.sync("uninstall", home=self.home)
        self.assertTrue(first.effects.running)
        self.assertTrue(second.effects.running)

    def test_update_carries_initial_aside_registration_and_refuses_removal_before_activation(self):
        options = cli.Options(platform="aside", platform_explicit=True, addon_skip=True)
        package = self.ghost / "versions/candidate"
        (package / "core").mkdir(parents=True)
        def prepare(*args, **kwargs):
            (self.ghost / "adapters/manifest.json").unlink()
            return package, {}
        self.enterContext(mock.patch.object(cli, "confirm_host_shutdown", return_value=True))
        self.enterContext(mock.patch.object(hosts, "confirm_project_trust", return_value=""))
        self.enterContext(mock.patch.object(source, "check_source_health", return_value=True))
        self.enterContext(mock.patch.object(cli.prerequisites, "install_prerequisites"))
        with mock.patch.object(source, "prepare_source", side_effect=prepare), \
                mock.patch.object(runner, "run_command", return_value=ToolResult(1)) as candidate:
            cli.dispatch(options, provenance={"root": str(self.home)}, execution_cause="update", update_core=({}, {}))
        request = json.loads(candidate.call_args.kwargs["env"][source.REQUEST_ENV])
        self.assertEqual(request["start_adapters"], ["aside"])
        with mock.patch.object(source, "install_request", return_value=request), \
                mock.patch.object(source, "recorded_core", return_value=({}, {})), \
                mock.patch.object(cli.transaction, "activate") as activate, \
                mock.patch.object(cli.adapters, "install") as install:
            with self.assertRaises(ValueError) as error:
                cli.dispatch(options)
            self.assertEqual(str(error.exception), cli.report.message("core_selection_changed"))
        activate.assert_not_called()
        install.assert_not_called()

    def test_doctor_uses_registered_aside_interpreter(self):
        manifest = self.ghost / "adapters/manifest.json"
        data = json.loads(manifest.read_text())
        expected = str(self.home / "registered-python")
        data["python_executables"] = {"aside": expected}
        manifest.write_text(json.dumps(data))
        with mock.patch.object(adapter_platform, "check_profile") as check:
            adapter_install.sync("doctor", home=self.home)
        self.assertEqual(check.call_args.kwargs["python_executable"], expected)

    def test_watcher_with_conflicting_token_or_windows_session_is_ambiguous(self):
        proc = subprocess.CompletedProcess([], 0, "311 " + " ".join(self.argv), "")
        with mock.patch.object(aside.subprocess, "run", return_value=proc), \
                mock.patch.object(hosts, "_process_argv", return_value=self.argv):
            with self.assertRaises(aside.AsideServiceError):
                aside._posix_watcher_pids("0", self.lifetime, self.script, token="wrong")
        row = dict(ProcessId=311, SessionId=2, CurrentSessionId=1, CommandLine=subprocess.list2cmdline(self.argv))
        with mock.patch.object(hosts, "_windows_process_rows", return_value=[row]):
            with self.assertRaises(aside.AsideServiceError):
                aside._windows_watcher_pids("0", self.lifetime, self.script, token=self.token)

    def test_recovery_requires_the_same_live_registration_before_service_effects(self):
        from installer.participant import PublishContext

        context = PublishContext(self.ghost, "installer", "gen", (self.ghost / "config.json",),
                                 lambda key, value: None)
        state = dict(registration=self.part.registration, profile="0", token=self.token,
                     was_running=True, stage="stopped")
        manifest = self.ghost / "adapters/manifest.json"
        current = json.loads(manifest.read_text())
        current["python_executables"]["aside"] = str(self.home / "other-python")
        manifest.write_text(json.dumps(current))
        for condition in ("changed", "removed"):
            if condition == "removed":
                manifest.unlink()
            with self.subTest(condition=condition):
                effects = FakeAsideEffects(running=False)
                with self.assertRaises(aside.AsideFailure):
                    for part in aside.recovery_participants(context, {"aside:0": state}, {}, effects=effects):
                        part.after_publish(context)
                self.assertEqual(effects.calls, [])

    def test_recovery_preserves_generation_after_barrier_clear(self):
        from installer.participant import PublishContext
        checkpoint = {}
        context = PublishContext(self.ghost, "installer", "gen", (self.ghost / "config.json",),
                                 lambda key, value: checkpoint.update(value))
        state = dict(registration=self.part.registration, profile="0", token=self.token, was_running=True,
                     stage="ready", barrier_generation="gen", pid=311)
        recovered, = aside.recovery_participants(context, {"aside:0": state}, {}, effects=FakeAsideEffects())
        recovered.after_publish(context)
        self.assertEqual(checkpoint["barrier_generation"], "gen")

    def test_cli_reports_unconfirmed_watcher_stop_without_traceback(self):
        error = aside.AsideServiceError("cannot verify watcher")
        with mock.patch.object(cli, "dispatch", side_effect=error):
            self.assertEqual(cli.main(["--platform", "aside", "--repair"]), error.exit_code)

    def test_wrong_interpreter_cannot_control_watcher_lifetime(self):
        proc = subprocess.CompletedProcess([], 0, "311 " + " ".join(self.argv), "")
        self.argv[0] = str(self.home / "forged-python")
        with mock.patch.object(aside.subprocess, "run", return_value=proc), \
                mock.patch.object(hosts, "_process_argv", return_value=self.argv):
            with self.assertRaises(aside.AsideServiceError):
                aside._posix_watcher_pids("0", self.lifetime, self.script, token=self.token,
                                         python_executable=self.part.python_executable)

    def test_mismatched_ack_generation_cannot_be_accepted_on_recovery_after_barrier_clear(self):
        from installer.participant import PublishContext
        context = PublishContext(self.ghost, "installer", "gen", (self.ghost / "config.json",),
                                 lambda key, value: None)
        state = dict(registration=self.part.registration, profile="0", token=self.token, was_running=True,
                     stage="ready", barrier_generation="gen", pid=311)
        recovered, = aside.recovery_participants(context, {"aside:0": state}, {})
        self.db.touch()
        ack = dict(pid=311, lifetime_id=self.token, ledger_root=str(self.ghost / "session-intent"), generation="old")
        self.lifetime.with_suffix(".ready").write_text(json.dumps(ack))
        with mock.patch.object(recovered.effects, "_pids", return_value=[311]), \
                mock.patch.object(adapter_platform, "check_profile"):
            with self.assertRaises(aside.AsideFailure):
                recovered.after_publish(context)


class PublishWritePermissionTests(PublishCase):
    def check_interrupted_save(self, *, phase="committed", saved=True, readable=True):
        dest = self.codex / "alpha"
        self.old_copy(dest)
        part = aside.AsideWatcherParticipant(self.ghost, dict(
            profile="0", token="token", script=str(self.home / READER), runtime_root=str(dest),
            lifetime_file=str(self.ghost / "adapters/aside-0.enabled")), effects=FakeAsideEffects())
        save = install_transaction.Journal.save
        commits = []

        def interrupt(journal):
            if journal.phase == phase and not commits:
                commits.append(journal.txid)
                if saved:
                    save(journal)
                raise OSError("interrupted journal save")
            save(journal)

        if not readable:
            self.enterContext(mock.patch.object(install_transaction.Journal, "load",
                                                side_effect=install_transaction.InstallTransactionError("unreadable")))
        with mock.patch.object(install_transaction.Journal, "save", interrupt):
            with self.assertRaises(install_transaction.InstallTransactionError) as failure:
                install_transaction.publish(self.request("codex", self.target("alpha", dest, "copy")),
                                            [part] if phase == "committed" else [])
        if not readable:
            self.assertIn("unreadable", str(failure.exception))
        if saved:
            # Exit 1 tells link_or_copy it may publish a second time over the same target.
            self.assertEqual(getattr(failure.exception, "exit_code", 1), 5)
        expected = phase if saved else "restored"
        self.assertEqual(self.journal(commits[0])["phase"], expected)
        self.assertEqual((dest / "SKILL.md").read_text(), "alpha v2\n" if saved else "v1\n")

    def test_publish_obeys_commit_on_disk_after_an_interrupted_save(self):
        self.check_interrupted_save()

    def test_publish_restores_when_commit_was_not_saved(self):
        self.check_interrupted_save(saved=False)

    def test_publish_keeps_files_if_commit_cannot_be_read(self):
        self.check_interrupted_save(readable=False)

    def test_file_only_publish_obeys_done_after_an_interrupted_save(self):
        self.check_interrupted_save(phase="done")

    def test_recovery_never_infers_rollback_from_an_unknown_publication_phase(self):
        dest = self.codex / "alpha"
        self.old_copy(dest)
        txid = install_transaction.publish(self.request("codex", self.target("alpha", dest, "copy")))
        journal = install_transaction.Journal.load(self.ghost, txid)
        journal.mark("unrecognized")
        with self.assertRaisesRegex(install_transaction.InstallTransactionError, "phase"):
            install_transaction.recover(self.ghost, txid)
        self.assertEqual((dest / "SKILL.md").read_text(), "alpha v2\n")

    def test_publish_enables_writes_after_durable_commit_and_never_rolls_it_back(self):
        dest = self.codex / "alpha"
        self.old_copy(dest)
        effects = FakeAsideEffects()
        part = aside.AsideWatcherParticipant(self.ghost, dict(
            profile="0", token="token", script=str(self.home / READER), runtime_root=str(dest),
            lifetime_file=str(self.ghost / "adapters/aside-0.enabled")), effects=effects)
        phases = []
        def fail_activation(*args):
            txid = self.record()["last_transaction"]["id"]
            phases.append(self.journal(txid)["phase"])
            raise OSError("activation failed")
        effects.enable_writes = fail_activation
        with self.assertRaises(install_transaction.InstallTransactionError):
            install_transaction.publish(self.request("codex", self.target("alpha", dest, "copy")), [part])
        self.assertEqual(phases, ["committed"])
        self.assertEqual((dest / "SKILL.md").read_text(), "alpha v2\n")


class WindowsVisibleProcessTests(unittest.TestCase):
    def test_visible_cli_requires_and_rechecks_creation_time(self):
        row = dict(ProcessId=301, ParentProcessId=1, Name="codex.exe", ExecutablePath=r"C:\Tools\codex.exe",
                   SessionId=1, CurrentSessionId=1, MainWindowHandle=15)
        with mock.patch.object(hosts, "_windows_process_rows", return_value=[row]):
            seen = hosts.observe_writers(["codex"], platform="win32")["codex"]
            self.assertEqual(seen.manual_pids, (301,))
            row["StartTime"] = 901
            seen = hosts.observe_writers(["codex"], platform="win32")["codex"]
        self.assertEqual(seen.desktop_apps[301].started, 901)
        with mock.patch.object(hosts, "_windows_process_command", return_value=ToolResult(0)) as run:
            hosts.request_writer_termination([301], platform="win32", desktop_apps=seen.desktop_apps)
        command = run.call_args.args[0]
        self.assertLess(command.index("StartTime.ToFileTimeUtc() -ne 901L"), command.index("CloseMainWindow()"))
        with self.assertRaises(ValueError):
            hosts.request_writer_termination([301], platform="win32")

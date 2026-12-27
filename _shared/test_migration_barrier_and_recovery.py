"""Test migration barriers, cross-volume rollback, recovery checkpoints and retention locks."""
from __future__ import annotations

import ast
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

SHARED = Path(__file__).resolve().parent
sys.path.insert(0, str(SHARED))

import content_digest  # noqa: E402
import file_lock  # noqa: E402
import install_lock  # noqa: E402
import install_transaction  # noqa: E402
import installed_payload  # noqa: E402
import ledger_access  # noqa: E402
import runtime_config  # noqa: E402
import state_retention  # noqa: E402
from installer_testing import installer_env  # noqa: E402


class MigrationBarrierTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ghost = self.root / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.source_a = self.root / "ledger-a"
        self.dest_b = self.root / "ledger-b"
        self.unrelated_c = self.root / "ledger-c"
        self.source_a.mkdir()
        self.env = {"GHOST_ALICE_GHOST_ROOT": str(self.ghost), "HOME": str(self.root)}

    def test_ledger_access_top_level_imports_are_stdlib_only(self):
        source = (SHARED / "ledger_access.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_level = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top_level.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level.add(node.module.split(".")[0])
        self.assertEqual(top_level - set(sys.stdlib_module_names) - {"__future__"}, set())
        self.assertNotIn("re", top_level)

    def test_write_read_update_and_clear_migration_barrier(self):
        self.assertEqual(
            ledger_access.migration_barrier_path(self.ghost),
            self.ghost / ledger_access.MIGRATION_BARRIER_FILE,
        )
        self.assertEqual(
            ledger_access.migration_barrier_path(env=self.env),
            self.ghost / ledger_access.MIGRATION_BARRIER_FILE,
        )
        self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=True))
        self.assertFalse(ledger_access.clear_migration_barrier(self.ghost, generation="gen-1"))

        written = ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.source_a,
            destination_root=self.dest_b,
            generation="gen-1",
            participants=("gateway", "aside:0"),
            phase="blocking",
        )
        self.assertEqual(written, self.ghost / "ledger-migration-barrier.json")
        barrier = ledger_access.read_migration_barrier(self.ghost, strict=True)
        self.assertIsNotNone(barrier)
        self.assertEqual(barrier["schema_version"], ledger_access.MIGRATION_BARRIER_SCHEMA)
        self.assertEqual(Path(barrier["source_root"]), self.source_a)
        self.assertEqual(Path(barrier["destination_root"]), self.dest_b)
        self.assertEqual(barrier["generation"], "gen-1")
        self.assertEqual(barrier["participants"], ["gateway", "aside:0"])
        self.assertEqual(barrier["phase"], "blocking")

        for phase in ("committed", "resuming"):
            ledger_access.write_migration_barrier(
                self.ghost,
                source_root=self.source_a,
                destination_root=self.dest_b,
                generation="gen-1",
                participants=["gateway"],
                phase=phase,
            )
            self.assertEqual(ledger_access.read_migration_barrier(self.ghost, strict=True)["phase"], phase)

        with self.assertRaises(ValueError):
            ledger_access.clear_migration_barrier(self.ghost, generation="wrong-gen")
        self.assertTrue(written.exists())

        self.assertTrue(ledger_access.clear_migration_barrier(self.ghost, generation="gen-1"))
        self.assertFalse(written.exists())
        self.assertFalse(ledger_access.clear_migration_barrier(self.ghost, generation="gen-1"))

    def test_write_migration_barrier_rejects_invalid_arguments(self):
        cases = [
            dict(source_root=Path("relative/a"), destination_root=self.dest_b, generation="g"),
            dict(source_root=self.source_a, destination_root=Path("relative/b"), generation="g"),
            dict(source_root=self.source_a, destination_root=self.source_a, generation="g"),
            dict(source_root=self.source_a, destination_root=self.source_a / "nested", generation="g"),
            dict(source_root=self.dest_b / "nested", destination_root=self.dest_b, generation="g"),
            dict(source_root=self.source_a, destination_root=self.dest_b, generation=""),
            dict(source_root=self.source_a, destination_root=self.dest_b, generation="   "),
            dict(source_root=self.source_a, destination_root=self.dest_b, generation="g", phase="unknown"),
            dict(source_root=self.source_a, destination_root=self.dest_b, generation="g", participants="gateway"),
            dict(source_root=self.source_a, destination_root=self.dest_b, generation="g", participants=[""]),
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    ledger_access.write_migration_barrier(self.ghost, **kwargs)
        self.assertFalse(ledger_access.migration_barrier_path(self.ghost).exists())

    def test_active_barrier_blocks_source_destination_and_subpaths_while_unrelated_remains_writable(self):
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.source_a,
            destination_root=self.dest_b,
            generation="gen-2",
            participants=("gateway",),
            phase="blocking",
        )
        for blocked in (self.source_a, self.source_a / "codex" / "s1", self.dest_b, self.dest_b / "claude" / "s2"):
            with self.subTest(blocked=blocked):
                with self.assertRaises(ledger_access.MigrationBarrierActive):
                    ledger_access.require_writable_root(blocked, env=self.env)

        # Unrelated root C is not affected by A -> B barrier.
        ledger_access.require_writable_root(self.unrelated_c, env=self.env)

        # Degrade marker writes also obey the active barrier.
        with mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(ledger_access.MigrationBarrierActive):
                ledger_access.write_degrade_marker(self.source_a, "codex", "s1")
            with self.assertRaises(ledger_access.MigrationBarrierActive):
                ledger_access.write_degrade_marker(self.dest_b, "claude", "s2")

    def test_corrupt_or_invalid_barrier_fails_closed(self):
        barrier_file = ledger_access.migration_barrier_path(self.ghost)
        valid = {
            "schema_version": ledger_access.MIGRATION_BARRIER_SCHEMA,
            "source_root": str(self.source_a),
            "destination_root": str(self.dest_b),
            "generation": "gen-3",
            "participants": ["gateway"],
            "phase": "blocking",
        }
        corrupt_payloads = [
            "{not json",
            "[]",
            json.dumps({**valid, "schema_version": "wrong.v99"}),
            json.dumps({**valid, "source_root": "relative/path"}),
            json.dumps({**valid, "destination_root": "relative/path"}),
            json.dumps({**valid, "generation": ""}),
            json.dumps({**valid, "participants": "not-a-list"}),
            json.dumps({**valid, "participants": [123]}),
            json.dumps({**valid, "phase": "bogus"}),
        ]
        for raw in corrupt_payloads:
            with self.subTest(raw=raw[:40]):
                barrier_file.write_text(raw, encoding="utf-8")
                self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=False))
                with self.assertRaises(ledger_access.MigrationBarrierActive):
                    ledger_access.read_migration_barrier(self.ghost, strict=True)
                with self.assertRaises(ledger_access.MigrationBarrierActive):
                    ledger_access.require_writable_root(self.unrelated_c, env=self.env)

        # A directory at the barrier path is unreadable and must also fail closed.
        barrier_file.unlink()
        barrier_file.mkdir()
        with self.assertRaises(ledger_access.MigrationBarrierActive):
            ledger_access.require_writable_root(self.unrelated_c, env=self.env)

    def test_nine_step_transition_retires_source_permanently_and_unblocks_destination_after_clear(self):
        # Step 2-4: barrier active, both A and B blocked.
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.source_a,
            destination_root=self.dest_b,
            generation="gen-9",
            participants=("gateway", "aside:0"),
            phase="blocking",
        )
        with self.assertRaises(ledger_access.MigrationBarrierActive):
            ledger_access.require_writable_root(self.source_a, env=self.env)
        with self.assertRaises(ledger_access.MigrationBarrierActive):
            ledger_access.require_writable_root(self.dest_b, env=self.env)

        # Step 5-7: A retired in config.json while barrier moves to committed/resuming; B still blocked.
        with mock.patch.dict(os.environ, self.env, clear=True):
            runtime_config.save_config({"retired_ledger_roots": [str(self.source_a)]})
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.source_a,
            destination_root=self.dest_b,
            generation="gen-9",
            participants=("gateway", "aside:0"),
            phase="resuming",
        )
        with self.assertRaises(ledger_access.RetiredLedgerRoot):
            ledger_access.require_writable_root(self.source_a, env=self.env)
        with self.assertRaises(ledger_access.MigrationBarrierActive):
            ledger_access.require_writable_root(self.dest_b, env=self.env)

        # Step 8: barrier cleared -> B is writable, A remains permanently retired!
        self.assertTrue(ledger_access.clear_migration_barrier(self.ghost, generation="gen-9"))
        ledger_access.require_writable_root(self.dest_b, env=self.env)
        with self.assertRaises(ledger_access.RetiredLedgerRoot):
            ledger_access.require_writable_root(self.source_a, env=self.env)


class CrossVolumeRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        from installer_testing import installer_observations
        self.enterContext(installer_observations())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "home"
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.src = root / "src"
        for name in ("alpha", "beta"):
            (self.src / name).mkdir(parents=True)
            (self.src / name / "SKILL.md").write_text(f"{name} v2\n", encoding="utf-8")
        self.codex = self.home / ".agents" / "skills"
        self.codex.mkdir(parents=True)
        env_patch = mock.patch.dict(os.environ, installer_env(self.home), clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.lock_generation = install_lock.acquire_lock(
            self.ghost / "install.lock", owner="installer:test:codex:xvol"
        )
        self.addCleanup(install_lock.release_lock, self.ghost / "install.lock", self.lock_generation)

    def _target(self, name: str, dest: Path) -> dict:
        return {
            "name": name,
            "kind": "skill",
            "provider": "core",
            "source": str(self.src / name),
            "source_commit": "c0ffee",
            "dest": str(dest),
            "mode": "copy",
        }

    def _request(self, *targets: dict) -> dict:
        return {
            "schema_version": 1,
            "host": "codex",
            "ghost_root": str(self.ghost),
            "installer": {"commit": "c0ffee", "schema_version": 1},
            "source": {"root": str(self.src), "commit": "c0ffee", "dirty": "clean", "hooks_path": "hooks"},
            "targets": list(targets),
        }

    def test_st_dev_mismatch_uses_same_volume_sibling_rollback_and_cleanup_completed_removes_it(self):
        dest = self.codex / "alpha"
        # First install creates a recorded managed copy.
        install_transaction.publish(self._request(self._target("alpha", dest)))
        (self.src / "alpha" / "SKILL.md").write_text("alpha v3\n", encoding="utf-8")

        with mock.patch.object(install_transaction, "_same_volume", return_value=False):
            txid = install_transaction.publish(self._request(self._target("alpha", dest)))

        journal = install_transaction.Journal.load(self.ghost, txid)
        rollback_path = Path(journal.data["targets"][0]["rollback"])
        sibling_dir = self.codex / ".ghost-alice-install-rollback"
        self.assertEqual(rollback_path.parent, sibling_dir)
        self.assertTrue(rollback_path.is_dir())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(sibling_dir.stat().st_mode), 0o700)
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "alpha v3\n")
        self.assertEqual((rollback_path / "SKILL.md").read_text(encoding="utf-8"), "alpha v2\n")

        # cleanup_completed recognizes the cross-volume rollback, removes it and removes empty dir.
        self.assertEqual(install_transaction.cleanup_completed(self.ghost), ())
        self.assertFalse(rollback_path.exists())
        self.assertFalse(sibling_dir.exists())
        self.assertFalse((self.ghost / "rollbacks" / txid).exists())

    def test_exdev_during_publish_relocates_rollback_and_restores_cleanly_on_failure(self):
        dest = self.codex / "alpha"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("alpha v1\n", encoding="utf-8")
        sibling_dir = self.codex / ".ghost-alice-install-rollback"

        real_rename = install_transaction._rename_path
        exdev_triggered = []
        relocated_paths = []
        update_reached = []

        def exdev_on_journal_root(source: Path, target: Path) -> None:
            if source == dest and str(target).startswith(str(self.ghost / "rollbacks")):
                exdev_triggered.append(target)
                raise OSError(errno.EXDEV, "Cross-device link", str(source), str(target))
            if source == dest and target.parent == sibling_dir:
                relocated_paths.append(target)
            return real_rename(source, target)

        def fail_record_update(*args, **kwargs):
            update_reached.append(True)
            raise OSError("disk full")

        with mock.patch.object(install_transaction, "_rename_path", side_effect=exdev_on_journal_root), \
                mock.patch.object(install_transaction.installed_payload, "update", side_effect=fail_record_update):
            with self.assertRaises(install_transaction.InstallTransactionError):
                install_transaction.publish(self._request(self._target("alpha", dest)))

        self.assertEqual(len(exdev_triggered), 1)
        self.assertEqual(len(relocated_paths), 1)
        self.assertEqual(update_reached, [True])
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "alpha v1\n")
        self.assertFalse(sibling_dir.exists())
        self.assertEqual(install_transaction.unfinished(self.ghost), [])

    def test_winerror_17_during_publish_and_crash_recovers_from_sibling_rollback_and_cleans_dir(self):
        dest = self.codex / "beta"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("beta v1\n", encoding="utf-8")
        sibling_dir = self.codex / ".ghost-alice-install-rollback"

        real_rename = install_transaction._rename_path

        def winerror_17_on_journal_root(source: Path, target: Path) -> None:
            if source == dest and str(target).startswith(str(self.ghost / "rollbacks")):
                err = OSError("Different drive")
                err.winerror = 17
                raise err
            return real_rename(source, target)

        with mock.patch.object(install_transaction, "_rename_path", side_effect=winerror_17_on_journal_root), \
                mock.patch.object(install_transaction.PublishBatch, "finalize", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                install_transaction.publish(self._request(self._target("beta", dest)))

        [txid] = install_transaction.unfinished(self.ghost)
        journal = install_transaction.Journal.load(self.ghost, txid)
        rollback_path = Path(journal.data["targets"][0]["rollback"])
        self.assertEqual(rollback_path.parent, sibling_dir)
        self.assertTrue(rollback_path.exists())
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "beta v2\n")

        lines = install_transaction.recover(self.ghost, txid)
        self.assertEqual(len(lines), 1)
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "beta v1\n")
        self.assertFalse(rollback_path.exists())
        self.assertFalse(sibling_dir.exists())
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "restored")

    def test_retained_cross_volume_original_preserves_journal_folder(self):
        dest = self.codex / "alpha"
        install_transaction.publish(self._request(self._target("alpha", dest)))
        # User edits installed copy before next update.
        (dest / "SKILL.md").write_text("user customized\n", encoding="utf-8")
        with mock.patch.object(install_transaction, "_same_volume", return_value=False):
            txid = install_transaction.publish(self._request(self._target("alpha", dest)))
        rollback_path = Path(install_transaction.Journal.load(self.ghost, txid).data["targets"][0]["rollback"])

        reasons = install_transaction.cleanup_completed(self.ghost)
        self.assertTrue(any("installed-content-changed" in r for r in reasons), reasons)
        self.assertTrue(rollback_path.exists())
        self.assertTrue((self.ghost / "rollbacks" / txid / "journal.json").is_file())


class RecoveryCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        from installer_testing import installer_observations
        self.enterContext(installer_observations())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "home"
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.src = root / "src"
        (self.src / "alpha").mkdir(parents=True)
        (self.src / "alpha" / "SKILL.md").write_text("alpha v2\n", encoding="utf-8")
        self.codex = self.home / ".agents" / "skills"
        self.codex.mkdir(parents=True)
        env_patch = mock.patch.dict(os.environ, installer_env(self.home), clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.lock_generation = install_lock.acquire_lock(
            self.ghost / "install.lock", owner="installer:test:codex:ckpt"
        )
        self.addCleanup(install_lock.release_lock, self.ghost / "install.lock", self.lock_generation)

    def _request(self, dest: Path) -> dict:
        return {
            "schema_version": 1,
            "host": "codex",
            "ghost_root": str(self.ghost),
            "installer": {"commit": "c0ffee", "schema_version": 1},
            "source": {"root": str(self.src), "commit": "c0ffee", "dirty": "clean", "hooks_path": "hooks"},
            "targets": [{
                "name": "alpha",
                "kind": "skill",
                "provider": "core",
                "source": str(self.src / "alpha"),
                "source_commit": "c0ffee",
                "dest": str(dest),
                "mode": "copy",
            }],
        }

    def test_recover_passes_journal_checkpoint_to_participants(self):
        dest = self.codex / "alpha"
        dest.mkdir()
        (dest / "SKILL.md").write_text("alpha v1\n", encoding="utf-8")

        class CheckpointParticipant:
            def __init__(self, log: list):
                self.log = log

            def before_publish(self, ctx):
                ctx.checkpoint("demo", {"was_running": True})

            def after_publish(self, ctx):
                raise KeyboardInterrupt("crash after publish")

            def before_restore(self, ctx):
                self.log.append(("before_restore", ctx.checkpoint is not None))
                assert ctx.checkpoint is not None
                ctx.checkpoint("demo_recovery", {"step": "before_restore"})

            def after_restore(self, ctx):
                self.log.append(("after_restore", ctx.checkpoint is not None))
                assert ctx.checkpoint is not None
                ctx.checkpoint("demo_recovery", {"step": "after_restore"})

        events: list = []
        with self.assertRaises(KeyboardInterrupt):
            install_transaction.publish(self._request(dest), [CheckpointParticipant(events)])
        [txid] = install_transaction.unfinished(self.ghost)

        install_transaction.recover(
            self.ghost,
            txid,
            participant_factory=lambda ctx, states, rec: [CheckpointParticipant(events)],
        )
        self.assertEqual(events, [("before_restore", True), ("after_restore", True)])
        journal = install_transaction.Journal.load(self.ghost, txid)
        self.assertEqual(journal.data["participants"]["demo_recovery"], {"step": "after_restore"})
        self.assertEqual(journal.phase, "restored")

    def test_uncommitted_recovery_persists_checkpoints_and_skips_completed_phases_on_retry(self):
        dest = self.codex / "alpha"
        dest.mkdir()
        (dest / "SKILL.md").write_text("alpha v1\n", encoding="utf-8")

        class InitialParticipant:
            def before_publish(self, ctx):
                ctx.checkpoint("p0", {"running": True})
                ctx.checkpoint("p1", {"running": True})

            def after_publish(self, ctx):
                raise KeyboardInterrupt("crash")

            def before_restore(self, ctx):
                pass

            def after_restore(self, ctx):
                pass

        with self.assertRaises(KeyboardInterrupt):
            install_transaction.publish(self._request(dest), [InitialParticipant()])
        [txid] = install_transaction.unfinished(self.ghost)

        calls: list[tuple[str, str]] = []
        fail_p1_after = [True]

        class TrackedParticipant:
            def __init__(self, name: str):
                self.name = name

            def before_publish(self, ctx):
                pass

            def after_publish(self, ctx):
                pass

            def before_restore(self, ctx):
                calls.append((self.name, "before_restore"))

            def after_restore(self, ctx):
                calls.append((self.name, "after_restore"))
                if self.name == "p1" and fail_p1_after[0]:
                    raise RuntimeError("p1 failed to restart")

        factory = lambda ctx, states, rec: [TrackedParticipant("p0"), TrackedParticipant("p1")]

        with self.assertRaises(install_transaction.InstallTransactionError):
            install_transaction.recover(self.ghost, txid, participant_factory=factory)

        journal = install_transaction.Journal.load(self.ghost, txid)
        self.assertEqual(journal.phase, "prepare")
        state = journal.data.get("recovery_state")
        self.assertIsInstance(state, dict)
        self.assertTrue(state.get("before_restore_done"))
        self.assertTrue(state.get("files_restored"))
        self.assertTrue(state.get("record_restored"))
        self.assertFalse(state.get("after_restore_done", False))
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "alpha v1\n")

        # Retry recovery: p0/p1 before_restore and p0 after_restore must NOT repeat!
        fail_p1_after[0] = False
        install_transaction.recover(self.ghost, txid, participant_factory=factory)
        self.assertEqual(
            calls,
            [
                ("p0", "before_restore"),
                ("p1", "before_restore"),
                ("p0", "after_restore"),
                ("p1", "after_restore"),
                ("p1", "after_restore"),  # Only p1 retries!
            ],
        )
        journal = install_transaction.Journal.load(self.ghost, txid)
        self.assertTrue(journal.data["recovery_state"]["after_restore_done"])
        self.assertEqual(journal.phase, "restored")

    def test_committed_recovery_persists_checkpoints_and_prevents_duplicate_resume(self):
        ledger_dir = self.ghost / "session-intent"
        ledger_dir.mkdir(parents=True)
        journal = install_transaction.Journal.begin(
            {"ghost_root": str(self.ghost), "host": "installer"},
            [{"name": "ledger", "kind": "data", "mode": "data", "dest": str(ledger_dir)}],
        )
        journal.checkpoint("p0", {"was_running": True})
        journal.checkpoint("p1", {"was_running": True})
        journal.mark("committed")

        calls: list[str] = []
        fail_p1 = [True]

        class ResumeParticipant:
            def __init__(self, name: str):
                self.name = name

            def before_publish(self, ctx):
                pass

            def after_publish(self, ctx):
                calls.append(self.name)
                if self.name == "p1" and fail_p1[0]:
                    raise RuntimeError("p1 resume failed")

            def before_restore(self, ctx):
                pass

            def after_restore(self, ctx):
                pass

        factory = lambda ctx, states, rec: [ResumeParticipant("p0"), ResumeParticipant("p1")]

        # First attempt: p0 resumes, p1 fails.
        with self.assertRaises(install_transaction.InstallTransactionError):
            install_transaction.recover(self.ghost, journal.txid, participant_factory=factory)
        loaded = install_transaction.Journal.load(self.ghost, journal.txid)
        self.assertEqual(loaded.phase, "committed")
        self.assertEqual(loaded.data["recovery_state"]["committed_resumed_participants"], [0])

        # Second attempt: p1 resumes, but mark('done') is interrupted.
        fail_p1[0] = False
        with mock.patch.object(install_transaction.Journal, "mark", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                install_transaction.recover(self.ghost, journal.txid, participant_factory=factory)
        loaded = install_transaction.Journal.load(self.ghost, journal.txid)
        self.assertEqual(loaded.phase, "committed")
        self.assertTrue(loaded.data["recovery_state"]["committed_resumed"])

        # Third attempt: neither participant is called again; journal reaches 'done'.
        install_transaction.recover(self.ghost, journal.txid, participant_factory=factory)
        self.assertEqual(calls, ["p0", "p1", "p1"])
        self.assertEqual(install_transaction.Journal.load(self.ghost, journal.txid).phase, "done")


class StateRetentionHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ghost = self.root / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.root), "GHOST_ALICE_GHOST_ROOT": str(self.ghost)},
            clear=True,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_append_and_record_failure_use_sibling_lock_file_not_target_file(self):
        locked_paths: list[Path] = []
        real_exclusive = file_lock.exclusive

        def recording_exclusive(path, *args, **kwargs):
            locked_paths.append(Path(path))
            return real_exclusive(path, *args, **kwargs)

        log = self.ghost / "io-trace.jsonl"
        with mock.patch.object(file_lock, "exclusive", side_effect=recording_exclusive):
            state_retention.append("io-trace", log, '{"ok": true}\n')
            state_retention.record_failure("install-staging", self.root / "stage", OSError("boom"))

        self.assertEqual(locked_paths[0], log.with_name("io-trace.jsonl.lock"))
        self.assertNotEqual(locked_paths[0], log)
        failure_record = state_retention.failure_record_path()
        self.assertEqual(locked_paths[1], failure_record.with_name(failure_record.name + ".lock"))
        self.assertNotEqual(locked_paths[1], failure_record)

    @unittest.skipIf(file_lock.fcntl is None, "requires flock")
    def test_sibling_lock_timeout_appends_without_rotation_and_records_timeout(self):
        path = self.ghost / "usage.jsonl"
        path.write_bytes(b"x" * 100 + b"\n")
        lock_file = path.with_name("usage.jsonl.lock")
        policy = state_retention.POLICIES["gateway-usage"]._replace(limit=64)
        done = threading.Event()

        def writer():
            state_retention.append("gateway-usage", path, '{"late": true}\n')
            done.set()

        with mock.patch.dict(state_retention.POLICIES, {"gateway-usage": policy}), \
                mock.patch.object(file_lock, "LOCK_WAIT_S", 0.15), \
                file_lock.exclusive(lock_file):
            thread = threading.Thread(target=writer)
            thread.start()
            finished = done.wait(5)
        thread.join(10)
        self.assertTrue(finished)
        self.assertTrue(path.read_bytes().endswith(b'{"late": true}\n'))
        self.assertFalse(path.with_name("usage.jsonl.1").exists())
        failures = [
            json.loads(line)
            for line in state_retention.failure_record_path().read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual((failures[-1]["policy"], failures[-1]["error_type"]), ("gateway-usage", "LockTimeout"))

    def test_default_roots_and_new_policies_match_managed_paths_and_exclude_user_files(self):
        home = self.root
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        with mock.patch.dict(os.environ, env, clear=True):
            roots = state_retention.default_roots()
        self.assertEqual(roots["antigravity_config"], home / ".gemini/config")
        self.assertEqual(roots["aside_root"], home / ".aside/u")
        self.assertEqual(roots["launch_agents"], home / "Library/LaunchAgents")
        self.assertEqual(roots["aside_autostart"], home / ".config/autostart")
        self.assertEqual(
            roots["aside_startup"],
            home / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup",
        )

        # Absolute XDG_CONFIG_HOME overrides aside_autostart; relative is ignored.
        xdg = home / "xdg" / "cfg"
        with mock.patch.dict(os.environ, dict(env, XDG_CONFIG_HOME=str(xdg)), clear=True):
            self.assertEqual(state_retention.default_roots()["aside_autostart"], xdg / "autostart")
        with mock.patch.dict(os.environ, dict(env, XDG_CONFIG_HOME="relative/cfg"), clear=True):
            self.assertEqual(state_retention.default_roots()["aside_autostart"], home / ".config/autostart")

        # Service launch_agent still overrides launch_agents when provided.
        service = {
            "state_path": str(home / ".ghost-alice/context-gateway/state.json"),
            "launch_agent": str(home / "custom-agents/org.ghost-alice.context-gateway.plist"),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            service_roots = state_retention.default_roots(service=service)
        self.assertEqual(service_roots["launch_agents"], home / "custom-agents")

        managed_cases = {
            ".ghost-alice/adapters/manifest.json": "adapter-runtime",
            ".gemini/config/plugins/ghost-alice/plugin.json": "antigravity-global-plugin",
            ".gemini/config/plugins/ghost-alice/hooks.json": "antigravity-global-plugin",
            ".gemini/config/hooks.json": "antigravity-global-plugin",
            ".gemini/config/rules/ghost-alice.md": "antigravity-global-plugin",
            ".gemini/config/skills/ghost-alice/SKILL.md": "antigravity-global-plugin",
            ".aside/u/0/AGENTS.md": "aside-profile-adapters",
            ".aside/u/0/skills/ghost-alice/SKILL.md": "aside-profile-adapters",
            "Library/LaunchAgents/org.ghost-alice.aside.0.plist": "aside-login-items",
            ".config/autostart/ghost-alice-aside-0.desktop": "aside-login-items",
            "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/Ghost-ALICE Aside 0.cmd":
                "aside-login-items",
            ".ghost-alice/ledger-migration-barrier.json": "ledger-migration-barrier",
            ".ghost-alice/session-logs/codex/s1/strict-hook-output.jsonl.lock": "audit-lock-files",
            ".ghost-alice/io-trace.jsonl.lock": "audit-lock-files",
            ".ghost-alice/state-retention-failures.jsonl.lock": "audit-lock-files",
            ".ghost-alice/install-state/codex-events.jsonl.lock": "audit-lock-files",
            ".claude/skills/.ghost-alice-install-rollback/rollback-alpha/SKILL.md": "cross-volume-rollbacks",
            ".agents/skills/.ghost-alice-install-rollback/rollback-beta/SKILL.md": "cross-volume-rollbacks",
            ".ghost-alice/runtime/current/.ghost-alice-install-rollback/rollback-_shared/x.py":
                "cross-volume-rollbacks",
        }
        for relative, expected in managed_cases.items():
            with self.subTest(path=relative):
                self.assertEqual(state_retention.entry_for(home / relative, roots), expected)

        self.assertEqual(
            state_retention.entry_for(home / ".ghost-alice/context-gateway/usage.jsonl.lock", service_roots),
            "audit-lock-files",
        )

        # User-owned Antigravity and Aside files MUST strictly return None!
        excluded_paths = (
            ".gemini/config/config.json",
            ".gemini/config/plugins/chrome-devtools-plugin/plugin.json",
            ".aside/u/0/state.db",
            ".aside/u/0/state.db-wal",
            ".aside/u/0/state.db-shm",
            ".aside/u/0/skills/user-skill/SKILL.md",
        )
        for relative in excluded_paths:
            with self.subTest(excluded=relative):
                self.assertIsNone(state_retention.entry_for(home / relative, roots))


class ProcessAttributionAndAsideWatcherRegressionTests(unittest.TestCase):
    """Verify writer attribution and watcher identity before process actions."""

    def setUp(self) -> None:
        if not hasattr(os, "getuid"):
            self.enterContext(mock.patch.object(os, "getuid", create=True, return_value=1000))

    def test_zero_regex_imports_in_owned_installer_modules(self):
        for rel in (
            "installer/hosts.py",
            "installer/aside_participant.py",
            "installer/transaction.py",
            "installer/record_move.py",
        ):
            path = SHARED / rel
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertNotIn("re", imported, f"{rel} must not import re")

    def test_unrelated_intent_and_aside_scripts_are_never_attributed(self):
        from installer import hosts
        from installer.runner import ToolResult

        rows = "201 1 /usr/bin/python3\n202 1 /usr/bin/python3\n203 1 /usr/bin/python3\n204 1 /usr/bin/python3\n"
        argv_map = {
            201: ["/usr/bin/python3", "/tmp/user/intent.py"],
            202: ["/usr/bin/python3", "/other/intent.py", "--global"],
            203: ["/usr/bin/python3", "/tmp/user/aside_sync.py", "--watch-profile"],
            204: ["/usr/bin/python3", "/other/aside/sync.py", "--profile", "0"],
        }
        with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)), \
                mock.patch.object(hosts, "_process_argv", side_effect=lambda pid, plat: argv_map[pid]):
            seen = hosts.observe_writers(["antigravity", "aside"], platform="linux")
        self.assertEqual(seen["antigravity"].state, "absent")
        self.assertEqual(seen["antigravity"].pids, ())
        self.assertEqual(seen["aside"].state, "absent")
        self.assertEqual(seen["aside"].pids, ())

        # Only scripts from the active checkout or a verified registration may be attributed.
        managed_argv_map = {
            201: ["/usr/bin/python3", "/home/u/.ghost-alice/adapters/bin/intent.py", "--global"],
            202: ["/usr/bin/python3", "/repo/.agents/ghost-alice/intent.py"],
            203: ["/usr/bin/python3", str(SHARED.parent / "platforms/antigravity/intent.py")],
            204: ["/usr/bin/python3", str(SHARED.parent / "platforms/aside/sync.py"), "--profile", "0"],
        }
        with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)), \
                mock.patch.object(hosts, "_process_argv", side_effect=lambda pid, plat: managed_argv_map[pid]):
            managed_seen = hosts.observe_writers(["antigravity", "aside"], platform="linux")
        self.assertEqual(managed_seen["antigravity"].state, "running")
        self.assertEqual(managed_seen["antigravity"].pids, (203,))
        self.assertEqual(managed_seen["aside"].state, "running")
        self.assertEqual(managed_seen["aside"].pids, (204,))

    def test_managed_aside_watcher_excluded_for_record_move_without_deadlocking(self):
        from installer import adapter_install, aside_participant, hosts, participants, record_move
        from installer.adapter_model import READER
        from installer.runner import ToolResult

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            ghost = home / ".ghost-alice"
            script = ghost / "adapters" / "bin" / "aside_sync.py"
            lifetime = ghost / "adapters" / "aside-0.enabled"
            (home / ".aside/u/0").mkdir(parents=True)
            with mock.patch.dict(os.environ, installer_env(home), clear=True), \
                    mock.patch.object(adapter_install, "_runtime_files", return_value={
                        READER: b"reader", ".ghost-alice/adapters/common-governance.md": b"common"}):
                adapter_install.sync("install", home=home)
                registered = aside_participant.participants(ghost)
            lifetime.with_suffix(".ready").write_text(json.dumps(dict(
                pid=301, lifetime_id=registered[0].token, ledger_root=str(ghost / "session-intent"), generation=None)))
            watcher_argv = [
                registered[0].python_executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                str(script),
                "--profile",
                "0",
                "--watch-profile",
                "--lifetime-file",
                str(lifetime),
                "--lifetime-id",
                registered[0].token,
            ]
            oneshot_argv = [
                "/usr/bin/python3",
                str(script),
                "--profile",
                "0",
                "--all-projects",
                "--session-id",
                "s1",
            ]
            rows = "301 1 /usr/bin/python3\n"
            with mock.patch.dict(os.environ, installer_env(home), clear=True), \
                    mock.patch.object(hosts, "sys", SimpleNamespace(platform="darwin", executable=sys.executable)), \
                    mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)), \
                    mock.patch.object(hosts, "_process_argv", return_value=watcher_argv):
                default_seen = hosts.observe_writers(["aside"], platform="darwin")
                excluded_seen = hosts.observe_writers(["aside"], platform="darwin", exclude_managed_watchers=True,
                                                        managed_watchers=registered)
                self.assertEqual(default_seen["aside"].state, "running")
                self.assertEqual(default_seen["aside"].pids, (301,))
                self.assertEqual(excluded_seen["aside"].state, "absent")
                self.assertEqual(excluded_seen["aside"].pids, ())

                # A watcher without a participant must block the move, even on the active installation path.
                current = home / "old-ledger"
                fixed = ghost / "session-intent"
                bindings = {current: {"hosts": {"aside": {}}}}
                with mock.patch.object(participants, "ledger_migration_participants", return_value=([], None)):
                    blocked = record_move._writers(current, fixed, bindings)
                self.assertEqual(blocked, [("move_host_running", {"host_name": "aside"})])
                with mock.patch.object(participants, "ledger_migration_participants", return_value=(registered, None)):
                    self.assertEqual(record_move._writers(current, fixed, bindings), [])

            # Non-watcher one-shot aside_sync.py MUST still block even with exclude_managed_watchers=True.
            with mock.patch.dict(os.environ, installer_env(home), clear=True), \
                    mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)), \
                    mock.patch.object(hosts, "_process_argv", return_value=oneshot_argv):
                still_blocking = hosts.observe_writers(["aside"], platform="darwin", exclude_managed_watchers=True)
                self.assertEqual(still_blocking["aside"].state, "running")
                self.assertEqual(still_blocking["aside"].pids, (301,))

    def test_windows_unverified_aside_and_antigravity_propagate_unknown_not_absent(self):
        from installer import hosts

        for exe_name, host_name in (
            ("Aside.exe", "aside"),
            ("Antigravity.exe", "antigravity"),
            ("aside-daemon.exe", "aside"),
            ("aside-memory-engine.exe", "aside"),
        ):
            for include_desktops in (False, True):
                row = {
                    "ProcessId": 5001,
                    "ParentProcessId": 1,
                    "SessionId": 1,
                    "CurrentSessionId": 1,
                    "Name": exe_name,
                    "ExecutablePath": rf"C:\Tools\Unknown\{exe_name}",
                    "CommandLine": rf'"C:\Tools\Unknown\{exe_name}"',
                    "ProductName": None,
                    "CodexRoot": None,
                    "MainWindowHandle": 900,
                    "StartTime": 133000000000000000,
                    "WindowLookupError": None,
                }
                with self.subTest(exe=exe_name, include_desktops=include_desktops), \
                        mock.patch.object(hosts, "_windows_process_rows", return_value=[row]):
                    seen = hosts.observe_writers([host_name], platform="win32", include_desktops=include_desktops)
                self.assertEqual(seen[host_name].state, "unknown")
                self.assertEqual(seen[host_name].pids, ())
                self.assertEqual(seen[host_name].desktop_apps, {})
                self.assertEqual(seen[host_name].windows_force, {})
                self.assertIn("5001", seen[host_name].detail)

        # Cross-session Windows Aside.exe also propagates as unknown (never targeted and never absent).
        other_session_row = {
            "ProcessId": 5002,
            "ParentProcessId": 1,
            "SessionId": 2,
            "CurrentSessionId": 1,
            "Name": "Aside.exe",
            "ExecutablePath": r"C:\Program Files\Aside\Aside.exe",
            "CommandLine": r'"C:\Program Files\Aside\Aside.exe"',
            "ProductName": "Aside",
            "CodexRoot": None,
            "MainWindowHandle": 901,
            "StartTime": 133000000000000000,
            "WindowLookupError": None,
        }
        with mock.patch.object(hosts, "_windows_process_rows", return_value=[other_session_row]):
            cross_seen = hosts.observe_writers(["aside"], platform="win32", include_desktops=False)
        self.assertEqual(cross_seen["aside"].state, "unknown")
        self.assertIn("different Windows session", cross_seen["aside"].detail)

    def test_posix_ps_error_raises_aside_service_error_instead_of_absent(self):
        import subprocess
        from installer import aside_participant

        effects = aside_participant.DefaultAsideWatcherEffects()
        script = Path("/home/u/.ghost-alice/adapters/bin/aside_sync.py")
        lifetime = Path("/home/u/.ghost-alice/adapters/aside-0.enabled")
        for side_effect in (
            OSError("ps missing"),
            subprocess.TimeoutExpired(cmd=["ps"], timeout=5),
            subprocess.CompletedProcess(["ps"], 1, "", "permission denied"),
        ):
            with self.subTest(case=type(side_effect).__name__), \
                    mock.patch.object(aside_participant.os, "name", "posix"), \
                    mock.patch.object(aside_participant.subprocess, "run", side_effect=[side_effect] if isinstance(side_effect, Exception) else None,
                                      return_value=None if isinstance(side_effect, Exception) else side_effect):
                with self.assertRaises(aside_participant.AsideServiceError) as caught:
                    effects.observe_running("0", lifetime, "tok0", script)
                self.assertEqual(caught.exception.phase, "observe")

    def test_windows_observe_running_and_confirm_ready_require_live_process_and_db_check(self):
        from installer import aside_participant, hosts

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            script = home / ".ghost-alice" / "adapters" / "bin" / "aside_sync.py"
            lifetime = home / ".ghost-alice" / "adapters" / "aside-0.enabled"
            lifetime.parent.mkdir(parents=True, exist_ok=True)
            lifetime.write_text("tok-win", encoding="utf-8")
            effects = aside_participant.DefaultAsideWatcherEffects()

            # Windows: .enabled file exists, but NO live Windows watcher process -> False!
            with mock.patch.object(aside_participant.os, "name", "nt"), \
                    mock.patch.object(hosts, "_windows_process_rows", return_value=[]):
                self.assertFalse(effects.observe_running("0", lifetime, "tok-win", script))

            # Windows: .enabled file deleted, but live Windows watcher process STILL running -> True!
            lifetime.unlink()
            live_row = {
                "ProcessId": 7777,
                "ParentProcessId": 1,
                "SessionId": 1,
                "CurrentSessionId": 1,
                "Name": "python.exe",
                "ExecutablePath": r"C:\Python314\python.exe",
                "CommandLine": (
                    f'"C:\\Python314\\python.exe" -I -B -X utf8 "{script}" '
                    f'--profile 0 --watch-profile --lifetime-file "{lifetime}" --lifetime-id tok-win'
                ),
            }
            with mock.patch.object(aside_participant.os, "name", "nt"), \
                    mock.patch.object(hosts, "_windows_process_rows", return_value=[live_row]):
                self.assertTrue(effects.observe_running("0", lifetime, "tok-win", script))

            # Windows: process query failure raises AsideServiceError(phase="observe").
            with mock.patch.object(aside_participant.os, "name", "nt"), \
                    mock.patch.object(hosts, "_windows_process_rows", side_effect=ValueError("CIM failed")):
                with self.assertRaises(aside_participant.AsideServiceError) as caught:
                    effects.observe_running("0", lifetime, "tok-win", script)
                self.assertEqual(caught.exception.phase, "observe")

            # confirm_ready verifies ALL THREE: live PID + matching token file + profile check when state.db exists!
            lifetime.write_text("tok-win", encoding="utf-8")
            state_db = home / ".aside" / "u" / "0" / "state.db"
            state_db.parent.mkdir(parents=True, exist_ok=True)
            state_db.write_bytes(b"")
            destination = home / ".ghost-alice/session-intent"
            ack = dict(pid=7777, lifetime_id="tok-win", ledger_root=str(destination), generation=None)
            lifetime.with_suffix(".ready").write_text(json.dumps(ack), encoding="utf-8")

            with mock.patch.object(aside_participant.os, "name", "nt"), \
                    mock.patch.object(ledger_access, "read_migration_barrier", return_value=None), \
                    mock.patch.object(ledger_access, "managed_adapter_root", return_value=destination), \
                    mock.patch.object(hosts, "_windows_process_rows", return_value=[live_row]):
                # Profile check fails -> not ready.
                with mock.patch.object(aside_participant.adapter_platform, "check_profile", side_effect=ValueError("bad schema")):
                    self.assertFalse(effects.confirm_ready(home, "0", 7777, script, lifetime, "tok-win"))
                # Wrong PID -> not ready.
                with mock.patch.object(aside_participant.adapter_platform, "check_profile", return_value=None):
                    self.assertFalse(effects.confirm_ready(home, "0", 8888, script, lifetime, "tok-win"))
                # All three valid -> ready!
                with mock.patch.object(aside_participant.adapter_platform, "check_profile", return_value=None) as check_spy:
                    self.assertTrue(effects.confirm_ready(home, "0", 7777, script, lifetime, "tok-win"))
                    check_spy.assert_called_once()

            # POSIX confirm_ready also verifies live PID + matching ps watcher entry + token + profile DB check!
            lifetime.with_suffix(".ready").write_text(json.dumps({**ack, "pid": 4242}), encoding="utf-8")
            with mock.patch.object(aside_participant, "os", SimpleNamespace(name="posix", kill=mock.Mock())), \
                    mock.patch.object(aside_participant, "_posix_watcher_pids", return_value=[4242]):
                with mock.patch.object(aside_participant.adapter_platform, "check_profile", return_value=None):
                    self.assertFalse(effects.confirm_ready(home, "0", 9999, script, lifetime, "tok-win"))
                    self.assertTrue(effects.confirm_ready(home, "0", 4242, script, lifetime, "tok-win"))
                lifetime.write_text("wrong-token", encoding="utf-8")
                with mock.patch.object(aside_participant.adapter_platform, "check_profile", return_value=None):
                    self.assertFalse(effects.confirm_ready(home, "0", 4242, script, lifetime, "tok-win"))

    def test_aside_recovery_after_publish_stays_at_ready_while_migration_barrier_active(self):
        from installer import aside_participant
        from installer.participant import PublishContext

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            ghost = home / ".ghost-alice"
            ghost.mkdir(parents=True)
            ledger_access.write_migration_barrier(
                ghost,
                source_root=home / "ledger-a",
                destination_root=home / "ledger-b",
                generation="gen-rec",
                participants=["aside:0"],
                phase="resuming",
            )
            reg = {
                "profile": "0",
                "token": "tok0",
                "home": str(home),
                "adapters_root": str(ghost / "adapters"),
                "runtime_root": str(ghost / "runtime" / "current"),
                "script": str(ghost / "adapters" / "bin" / "aside_sync.py"),
                "lifetime_file": str(ghost / "adapters" / "aside-0.enabled"),
                "login_file": str(home / "Library" / "LaunchAgents" / "org.ghost-alice.aside.0.plist"),
                "manifest_path": str(ghost / "adapters" / "manifest.json"),
                "config_path": str(ghost / "config.json"),
            }
            effects = mock.Mock()
            effects.observe_running.return_value = True
            part = aside_participant.AsideWatcherParticipant(ghost, reg, effects=effects, platform="darwin")
            part.affected = True
            part.recovering = True
            part.pid = 4242
            part.was_running = True
            part.stopped = True

            checkpoints: dict[str, dict] = {}
            ctx = PublishContext(
                ghost_root=ghost,
                host="installer",
                txid="tx-rec",
                destinations=(ghost / "config.json",),
                checkpoint=lambda key, value: checkpoints.__setitem__(key, dict(value)),
            )
            effects.confirm_ready.return_value = False
            with self.assertRaises(aside_participant.AsideFailure):
                part.after_publish(ctx)
            effects.confirm_ready.return_value = True
            part.after_publish(ctx)
            self.assertEqual(part.stage, aside_participant.STAGE_READY)
            self.assertEqual(checkpoints["aside:0"]["stage"], aside_participant.STAGE_READY)
            effects.enable_writes.assert_not_called()

            # Once barrier is cleared, enable_writes transitions to STAGE_WRITE_ENABLED.
            ledger_access.clear_migration_barrier(ghost, generation="gen-rec")
            part.enable_writes(restored=False)
            self.assertEqual(part.stage, aside_participant.STAGE_WRITE_ENABLED)
            effects.enable_writes.assert_called_once()


class MigrationHardeningRegressionTests(unittest.TestCase):
    """Recheck active writers, migration barriers and database identity before cleanup."""

    def setUp(self) -> None:
        from installer_testing import destination_fixture, installer_observations
        import install_hooks

        self.enterContext(installer_observations())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.a = self.home / "checkout" / "session-intent"
        self.b = self.ghost / "session-intent"
        self.a.mkdir(parents=True)
        self.env = installer_env(self.home)
        self.enterContext(mock.patch.dict(os.environ, self.env, clear=True))
        self.ledger = ledger_access.load_ledger()
        self.ledger.record_turn(root=self.a, platform="claude", session_id="s-b06", raw_input="migrated user input")

        claude_dir = self.home / ".claude"
        claude_dir.mkdir(parents=True)
        shared_dir = self.ghost / "runtime" / "current" / "_shared"
        shared_dir.mkdir(parents=True)
        dest = destination_fixture(self.home)
        dest.update(
            ghost_root=str(self.ghost),
            platform_dir=str(claude_dir),
            ledger_root=str(self.a),
            runtime_shared_dir=str(shared_dir),
        )
        install_hooks.install_hook("claude", destination=dest)
        self.lock_ctx = install_lock.command_lock(self.ghost / "install.lock", owner="test:b06-b14")
        self.enterContext(self.lock_ctx)

    def test_corrupt_or_mismatched_barrier_blocks_committed_recovery(self):
        self.b.mkdir(parents=True, exist_ok=True)
        cases = (
            ("corrupt", lambda bf: bf.write_text("{broken json", encoding="utf-8")),
            (
                "wrong-generation",
                lambda bf: ledger_access.write_migration_barrier(
                    self.ghost,
                    source_root=self.a,
                    destination_root=self.b,
                    generation="other-generation",
                    participants=[],
                    phase="resuming",
                ),
            ),
            (
                "wrong-roots",
                lambda bf: ledger_access.write_migration_barrier(
                    self.ghost,
                    source_root=self.home / "other-a",
                    destination_root=self.b,
                    generation="expected-gen",
                    participants=[],
                    phase="resuming",
                ),
            ),
        )
        for label, mutate_barrier in cases:
            with self.subTest(case=label):
                journal = install_transaction.Journal.begin(
                    {"ghost_root": str(self.ghost), "host": "installer"},
                    [{"name": "ledger", "kind": "data", "mode": "data", "dest": str(self.b)}],
                )
                journal.data["migration_barrier"] = {
                    "generation": "expected-gen",
                    "source_root": str(self.a),
                    "destination_root": str(self.b),
                    "participants": [],
                }
                journal.mark("committed")
                barrier_file = ledger_access.migration_barrier_path(self.ghost)
                mutate_barrier(barrier_file)
                try:
                    with self.assertRaises(install_transaction.InstallTransactionError):
                        install_transaction.recover(self.ghost, journal.txid)
                    reloaded = install_transaction.Journal.load(self.ghost, journal.txid)
                    self.assertEqual(reloaded.phase, "committed")
                    self.assertFalse((reloaded.data.get("recovery_state") or {}).get("barrier_cleared", False))
                finally:
                    if barrier_file.exists():
                        barrier_file.unlink()
                    journal.mark("done")

    def test_migrate_ledger_exdev_updates_journal_rollback_path_and_recovers(self):
        from installer import participants, transaction

        self.b.mkdir(parents=True, exist_ok=True)
        (self.b / "existing.txt").write_text("existing-b", encoding="utf-8")
        config_path = self.ghost / "config.json"
        original_config = config_path.read_bytes()
        real_rename = install_transaction._rename_path
        relocated_seen: list[Path] = []

        def exdev_on_config(source: Path, target: Path) -> None:
            if source == config_path and str(target).startswith(str(self.ghost / "rollbacks")):
                raise OSError(errno.EXDEV, "Cross-device link", str(source), str(target))
            if source == config_path and target.parent.name == install_transaction.ROLLBACK_SIBLING_DIRNAME:
                relocated_seen.append(target)
            return real_rename(source, target)

        def abort_at_committed(journal, phase):
            if phase == "committed":
                raise KeyboardInterrupt("simulated crash after publish before committed")
            journal.data["phase"] = phase
            journal.save()

        with mock.patch.object(participants, "ledger_migration_participants", return_value=([], None)), \
                mock.patch.object(install_transaction, "_rename_path", side_effect=exdev_on_config), \
                mock.patch.object(install_transaction.Journal, "mark", abort_at_committed):
            with self.assertRaises(KeyboardInterrupt):
                transaction.migrate_ledger(self.a, writers_stopped=True)

        self.assertEqual(len(relocated_seen), 1)
        [txid] = install_transaction.unfinished(self.ghost)
        journal = install_transaction.Journal.load(self.ghost, txid)
        config_targets = [t for t in journal.data["targets"] if Path(t["dest"]) == config_path]
        self.assertEqual(len(config_targets), 1)
        self.assertEqual(Path(config_targets[0]["rollback"]), relocated_seen[0])
        self.assertTrue(relocated_seen[0].is_file())

        # Recovery restores config.json from the sibling rollback and clears the matching barrier!
        install_transaction.recover(self.ghost, txid)
        self.assertEqual(config_path.read_bytes(), original_config)
        self.assertFalse(relocated_seen[0].exists())
        self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=True))
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "restored")

    def test_migrate_ledger_rechecks_external_writers_before_snapshot(self):
        from installer import hosts, participants, transaction

        with mock.patch.object(participants, "ledger_migration_participants", return_value=([], None)), \
                mock.patch.object(
                    hosts,
                    "observe_writers",
                    return_value={"claude": hosts.WriterObservation("unknown", "late unverified writer")},
                ), \
                mock.patch.object(self.ledger, "snapshot_roots", side_effect=AssertionError("must not snapshot")):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(result.status, "restored")
        self.assertIn("late unverified writer", result.detail)
        self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=True))
        self.assertTrue(self.a.is_dir())
        self.assertFalse(self.b.exists())

    def _hold_cleanup(self):
        from installer import participants, transaction

        # Complete migration while holding cleanup so A stays on disk with destination_proof recorded.
        with mock.patch.object(participants, "ledger_migration_participants", return_value=([], None)), \
                mock.patch.object(install_transaction, "cleanup_completed", return_value=()):
            res = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(res.status, "cleanup_failed")
        self.assertTrue(self.a.is_dir())

        journal = next(
            install_transaction.Journal.load(self.ghost, p.name)
            for p in install_transaction.rollbacks_root(self.ghost).iterdir()
            if install_transaction.Journal.load(self.ghost, p.name).data.get("source_cleanup")
        )
        removal = journal.data["source_cleanup"]
        self.assertIn("destination_proof", removal)
        self.assertGreaterEqual(removal["destination_proof"]["event_count"], 1)
        return journal

    def _record_reply(self):
        owner = dict(platform="claude", session_id="s-b06")
        event = self.ledger.read_session_state(root=self.a, **owner)["latest_input_event_id"]
        self.ledger.record_reply_text(
            root=self.a, **owner, observation_id="reply", body_digest=self.ledger.text_digest("answer"),
            text="answer", input_event_id=event, registration_sequence=None, intent_at_delivery=None,
        )

    def test_cleanup_rejects_in_place_pre_reply_restore_and_accepts_later_growth(self):
        from installer import transaction

        pre_reply = (self.a / "ghost-state.sqlite3").read_bytes()
        self._record_reply()
        removal = self._hold_cleanup().data["source_cleanup"]
        db = self.b / "ghost-state.sqlite3"
        migrated = db.read_bytes()
        db.write_bytes(pre_reply)
        with self.assertRaisesRegex(ValueError, "core_reply"):
            transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.is_dir())
        db.write_bytes(migrated)
        self.ledger.record_turn(root=self.b, platform="claude", session_id="s-b06", raw_input="later input")
        self.assertEqual(transaction.cleanup_record_source(self.ghost, removal), "removed")

    def test_cleanup_verifies_session_checks_and_source_identity_before_deletion(self):
        from installer import transaction

        name = "session-checks.sqlite3"
        with closing(sqlite3.connect(self.a / name)) as db, db:
            db.execute("CREATE TABLE checks (text TEXT)")
            db.execute("INSERT INTO checks VALUES ('retained')")
        removal = self._hold_cleanup().data["source_cleanup"]
        source = self.home / "original"
        self.a.rename(source)
        shutil.copytree(source, self.a)
        with self.assertRaisesRegex(ValueError, "identity"):
            transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.is_dir())
        shutil.rmtree(self.a)
        source.rename(self.a)
        (self.a / name).rename(self.home / name)
        with self.assertRaisesRegex(ValueError, "source changed"):
            transaction.cleanup_record_source(self.ghost, removal)
        (self.home / name).rename(self.a / name)
        (self.b / name).unlink()
        with self.assertRaisesRegex(ValueError, "session-checks"):
            transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.is_dir())

    def test_cleanup_retry_after_partial_deletion_still_requires_reply_history(self):
        from installer import transaction

        pre_reply = (self.a / "ghost-state.sqlite3").read_bytes()
        self._record_reply()
        journal = self._hold_cleanup()
        db = self.b / "ghost-state.sqlite3"
        migrated = db.read_bytes()

        def interrupted(path):
            self.assertEqual(path, self.a)
            (path / "ghost-state.sqlite3").unlink()
            raise PermissionError("interrupted removal")

        with mock.patch.object(install_transaction, "_remove_path", side_effect=interrupted):
            with self.assertRaisesRegex(PermissionError, "interrupted removal"):
                transaction.cleanup_record_source(self.ghost, journal.data["source_cleanup"])
        db.write_bytes(pre_reply)
        with self.assertRaisesRegex(install_transaction.InstallTransactionError, "core_reply"):
            install_transaction.cleanup_completed(self.ghost, record_source_cleanup=transaction.cleanup_record_source)
        self.assertTrue(self.a.exists())
        self.assertTrue(journal.folder.exists())
        db.write_bytes(migrated)
        self.assertEqual(install_transaction.cleanup_completed(
            self.ghost, record_source_cleanup=transaction.cleanup_record_source), ())
        self.assertFalse(self.a.exists())

    def test_migration_never_seals_an_altered_private_snapshot_as_its_history(self):
        from installer import transaction

        pre_reply = (self.a / "ghost-state.sqlite3").read_bytes()
        self._record_reply()
        publish = install_transaction.ReplacementBatch.publish

        def changed_snapshot(batch):
            publish(batch)
            (Path(batch.targets[0][0]) / "ghost-state.sqlite3").write_bytes(pre_reply)

        with mock.patch.object(install_transaction.ReplacementBatch, "publish", changed_snapshot):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(result.status, "restored", result)
        self.assertIn("snapshot", result.detail)
        self.assertTrue(self.a.is_dir())

    def test_cleanup_rejects_a_modified_snapshot_even_if_b_lost_the_same_reply(self):
        from installer import transaction

        pre_reply = (self.a / "ghost-state.sqlite3").read_bytes()
        self._record_reply()
        journal = self._hold_cleanup()
        (journal.folder / "input" / "ledger" / "ghost-state.sqlite3").write_bytes(pre_reply)
        (self.b / "ghost-state.sqlite3").write_bytes(pre_reply)
        with self.assertRaisesRegex(ValueError, "snapshot"):
            transaction.cleanup_record_source(self.ghost, journal.data["source_cleanup"])
        self.assertTrue(self.a.exists())

    def test_cleanup_rechecks_identity_after_history_comparison(self):
        from installer import transaction

        removal = self._hold_cleanup().data["source_cleanup"]
        db = self.b / "ghost-state.sqlite3"
        verify = self.ledger.verify_moved_source

        def exchanged_after_verification(*args, **kwargs):
            baseline = verify(*args, **kwargs)
            backup = self.home / "original-b.sqlite3"
            db.rename(backup)
            shutil.copyfile(backup, db)
            return baseline

        with mock.patch.object(self.ledger, "verify_moved_source", side_effect=exchanged_after_verification):
            with self.assertRaisesRegex(ValueError, "identity"):
                transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.exists())

    def test_cleanup_requires_the_published_binding_when_the_host_is_still_installed(self):
        from installer import transaction

        removal = self._hold_cleanup().data["source_cleanup"]
        config = runtime_config.load_config(strict=True)
        config["install_locations"]["claude"]["ledger_root"] = str(self.home / "elsewhere")
        runtime_config.save_config(config)
        with self.assertRaisesRegex(ValueError, "binding"):
            transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.exists())

    def test_commit_barrier_update_failure_preserves_journal_commit_and_b(self):
        from installer import transaction

        write = ledger_access.write_migration_barrier

        def fail_after_commit(*args, **kwargs):
            if kwargs["phase"] == "committed":
                raise OSError("barrier update interrupted")
            return write(*args, **kwargs)

        with mock.patch.object(ledger_access, "write_migration_barrier", side_effect=fail_after_commit):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(result.status, "resume_incomplete", result)
        [txid] = install_transaction.unfinished(self.ghost)
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "committed")
        self.assertTrue(self.b.is_dir())
        install_transaction.recover(self.ghost, txid)
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "done")
        self.assertTrue(self.b.is_dir())

    def test_commit_save_error_after_atomic_rename_does_not_roll_back_b(self):
        from installer import transaction

        save = install_transaction.Journal.save

        def raise_after_save(journal):
            save(journal)
            if journal.phase == "committed":
                raise OSError("post-rename error")

        with mock.patch.object(install_transaction.Journal, "save", raise_after_save):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(result.status, "resume_incomplete", result)
        [txid] = install_transaction.unfinished(self.ghost)
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "committed")
        self.assertTrue(self.b.is_dir())

    def test_recovery_rejects_conflicting_barrier_before_rollback_or_participant_effects(self):
        from installer import transaction

        mark = install_transaction.Journal.mark

        def crash_before_commit(journal, phase):
            if phase == "committed":
                raise KeyboardInterrupt("pre-commit")
            mark(journal, phase)

        with mock.patch.object(install_transaction.Journal, "mark", crash_before_commit):
            with self.assertRaises(KeyboardInterrupt):
                transaction.migrate_ledger(self.a, writers_stopped=True)
        [txid] = install_transaction.unfinished(self.ghost)
        config = self.ghost / "config.json"
        published = config.read_bytes()
        for generation, phase in ((txid, "committed"), ("unrelated", "blocking")):
            with self.subTest(generation=generation):
                ledger_access.write_migration_barrier(
                    self.ghost, source_root=self.a, destination_root=self.b, generation=generation, phase=phase)
                factory = mock.Mock(return_value=[])
                with self.assertRaises(install_transaction.InstallTransactionError):
                    install_transaction.recover(self.ghost, txid, participant_factory=factory)
                self.assertEqual(config.read_bytes(), published)
                self.assertTrue(self.b.is_dir())
                factory.assert_not_called()
        ledger_access.clear_migration_barrier(self.ghost, generation="unrelated")
        with self.assertRaisesRegex(install_transaction.InstallTransactionError, "barrier"):
            install_transaction.recover(self.ghost, txid)
        self.assertEqual(config.read_bytes(), published)
        self.assertTrue(self.b.is_dir())

    def test_cleanup_checks_project_processes_even_without_global_adapter_bindings(self):
        from installer import transaction, hosts

        removal = self._hold_cleanup().data["source_cleanup"]

        def writers(platforms, *, include_desktops=False, desktop_hosts=None):
            if "antigravity" in platforms:
                self.assertTrue(include_desktops)
                self.assertEqual(desktop_hosts, ())
            return {host: hosts.WriterObservation("running" if host == "antigravity" else "absent")
                    for host in platforms}

        with mock.patch.object(hosts, "observe_writers", side_effect=writers):
            with self.assertRaisesRegex(ValueError, "antigravity writer running"):
                transaction.cleanup_record_source(self.ghost, removal)
        self.assertTrue(self.a.exists())

    def test_swapped_valid_sqlite_db_preserves_a_while_normal_appends_allow_cleanup(self):
        from installer import gateway_participant, transaction

        removal = self._hold_cleanup().data["source_cleanup"]

        # Build a DIFFERENT valid SQLite DB (passes PRAGMA integrity_check, lacks A's migrated history).
        other_root = self.home / "different-valid-ledger"
        other_root.mkdir()
        self.ledger.record_turn(root=other_root, platform="claude", session_id="unrelated", raw_input="different db")
        other_db_bytes = (other_root / "ghost-state.sqlite3").read_bytes()

        b_db = self.b / "ghost-state.sqlite3"
        original_b_bytes = b_db.read_bytes()

        # Case 1: in-place overwrite with different valid SQLite DB (same inode, missing migrated history) -> preserve A!
        b_db.write_bytes(other_db_bytes)
        try:
            with mock.patch.object(gateway_participant, "participants", return_value=[]):
                with self.assertRaises(ValueError):
                    transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir(), "Retired ledger A must be preserved when B lacks migrated history")
        finally:
            b_db.write_bytes(original_b_bytes)

        # Case 2: replace B DB with a brand-new inode containing even a copy -> identity mismatch preserves A!
        swapped = self.b / "swapped.sqlite3"
        swapped.write_bytes(other_db_bytes)
        backup_b = self.home / "backup-b.sqlite3"
        b_db.rename(backup_b)
        swapped.rename(b_db)
        try:
            with mock.patch.object(gateway_participant, "participants", return_value=[]):
                with self.assertRaises(ValueError):
                    transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir(), "Retired ledger A must be preserved when B DB file was replaced")
        finally:
            b_db.unlink()
            backup_b.rename(b_db)

        # Case 3: normal new turns appended to B AFTER migration MUST still allow cleanup_record_source() to succeed!
        self.ledger.record_turn(root=self.b, platform="claude", session_id="s-b06", raw_input="post-migration turn 2")
        self.ledger.record_turn(root=self.b, platform="claude", session_id="new-session", raw_input="another session")
        with mock.patch.object(gateway_participant, "participants", return_value=[]):
            status = transaction.cleanup_record_source(self.ghost, removal)
        self.assertEqual(status, "removed")
        self.assertFalse(self.a.exists())
        self.assertEqual(
            self.ledger.read_session_state(root=self.b, platform="claude", session_id="s-b06")["latest_input_digest"],
            self.ledger.text_digest("post-migration turn 2"),
        )


if __name__ == "__main__":
    unittest.main()

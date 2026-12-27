"""installer.lifecycle: uninstall (selected, addon, full) and repair flows.

Expected texts and decisions come from installer_lib/uninstall.sh:283-488 and installer_lib/install.sh:655-726.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import shutil
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_testing  # noqa: E402
import install_transaction  # noqa: E402
from installer_assets import path_entry_kind  # noqa: E402
from context_gateway_model import LABEL  # noqa: E402
from installer import lifecycle, locations, runner  # noqa: E402
from installer.runner import InstallerExit, ToolResult  # noqa: E402
from installer.transaction import migrate_record  # noqa: E402
from installer_testing import (hook_status, FakeRunner, destination_fixture, installer_observations,
                               make_context, make_source, quiet, use_source)  # noqa: E402


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.source = make_source(root / "src")
        self.enterContext(use_source(self.source))
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                               "GHOST_ALICE_INSTALL_LOCALE": "en"}, clear=False)
        self.env.start()
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GHOST_ALICE_RUNTIME_SHARED_DIR", "GHOST_ALICE_GHOST_ROOT"):
            os.environ.pop(key, None)
        quiet(self.home)
        self.ghost = self.home / ".ghost-alice"
        self.ctx = make_context(self.home, "claude")
        self.ctx.skills_dir.mkdir(parents=True)
        self.patches = contextlib.ExitStack()
        self.calls: list[str] = []
        import install_lock
        self.patches.enter_context(install_lock.command_lock(self.ghost / 'install.lock', owner='lifecycle-test'))
        self.patches.enter_context(installer_observations())

    def tearDown(self):
        self.patches.close()
        self.env.stop()
        self.temp.cleanup()

    def stub(self, target: str, result=None, side_effect=None):
        name = target.rsplit(".", 1)[-1]

        def record(*args, **kwargs):
            self.calls.append(name)
            if side_effect is not None:
                return side_effect(*args, **kwargs)
            return result

        patched = self.patches.enter_context(mock.patch(target, side_effect=record))
        return patched

    def stub_removal_flow(self):
        self.stub("installer.addons.resume_pending_uninstalls")
        self.stub("installer.addons.uninstall_addon", 0)
        self.stub("installer.addons.dependents_rc", 0)
        self.stub("installer.transaction.guard_gateway_removal", 0)
        self.stub("installer.transaction.remove_installed_target", side_effect=lambda ctx, label, path, **kwargs:
                  {"action": "removed" if kwargs.get("apply_changes", True) else "would-remove"})
        self.stub("installer.hosts.remove_claude_bootstrap_if_unused", True)
        self.stub("installer.hosts.remove_codex_bootstrap_if_unused", True)
        self.stub("installer.hosts.install_hooks", hook_status(action="uninstall", status="removed"))
        self.stub("installer.lifecycle.run_full_uninstall", 0)

    @staticmethod
    def captured(fn, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()


class ArgumentTests(LifecycleCase):
    def test_parse_uninstall_args(self):
        # uninstall.sh:284-301
        request = lifecycle.parse_uninstall_args(["--addon", "noop", "alpha", "--force", "--addon", "rich", "fam"])
        self.assertEqual(request, lifecycle.UninstallRequest(addon_ids=["noop", "rich"], skills=["alpha", "fam"], force=True))
        self.assertEqual(lifecycle.parse_uninstall_args([]), lifecycle.UninstallRequest())
        _, out = self.captured(lambda: self.assertRaises(InstallerExit, lifecycle.parse_uninstall_args, ["alpha", "--addon"]))
        self.assertIn("[ERROR] --addon requires an addon id", out)


class UninstallTests(LifecycleCase):
    def test_full_removal_reports_the_relation_observed_before_record_deletion(self):
        import installed_payload
        import install_lock
        import runtime_config
        root = (self.source / 'records').resolve()
        root.mkdir()
        evidence = root / 'kept.txt'
        evidence.write_text('existing work')
        with install_lock.command_lock(self.ghost / 'install.lock', owner='test'):
            installed_payload.update(self.ghost, {'source': {'root': str(self.source.resolve())}})
        runtime_config.save_config({'install_locations': {'claude': {'ledger_root': str(root)}}})
        other_hooks = self.home / '.codex/hooks.json'
        other_hooks.parent.mkdir(exist_ok=True)
        other_hooks.write_text('{"hooks": null}')
        config_before = runtime_config.config_path().read_bytes()
        def remove(*args, **kwargs):
            installed_payload.path(self.ghost).unlink()
            return ToolResult(3)
        with mock.patch.object(lifecycle.runner, 'run_tool', side_effect=remove):
            code, output = self.captured(lifecycle.run_full_uninstall, self.ctx)
        self.assertEqual(code, 3)
        self.assertIn(str(root), output)
        self.assertIn(str(self.source.resolve()), output)
        self.assertIn('codex', output)
        self.assertEqual(runtime_config.config_path().read_bytes(), config_before)
        self.assertEqual(evidence.read_text(), 'existing work')

    def test_full_removal_does_not_display_retired_records_as_the_current_location(self):
        from installer import transaction
        retired = self.source / 'retired-records'
        retired.mkdir()
        current = self.ghost / 'ledger'
        unknown = self.home / 'unknown-records'
        observed = transaction.LedgerLocations({
            retired: dict(hosts={'claude': {}}, state='retired', source_root=None),
            current: dict(hosts={'claude': {}}, state='fixed', source_root=None),
            unknown: dict(hosts={'claude': {}}, state='unknown', source_root=None),
        })
        def remove(*args, **kwargs):
            retired.rmdir()
            return ToolResult(0)
        with mock.patch.object(lifecycle.record_move, 'read_locations', return_value=observed), \
                mock.patch.object(lifecycle.runner, 'run_tool', side_effect=remove):
            code, output = self.captured(lifecycle.run_full_uninstall, self.ctx)
        self.assertEqual(code, 0)
        self.assertFalse(retired.exists())
        self.assertNotIn(str(retired), output)
        self.assertNotIn(str(current), output)
        self.assertIn(lifecycle.report.message('move_relation_unknown', current_path=unknown), output)

    def test_addon_only_removal(self):
        # uninstall.sh:303-358
        self.stub_removal_flow()
        addons_dir = self.ghost / "addons" / "claude"
        addons_dir.mkdir(parents=True)
        (addons_dir / "known.json.removing").write_text("{}", encoding="utf-8")
        results = {"gone": 1, "known": 1, "kept": 2, "noop": 0}
        self.patches.close()
        self.patches = contextlib.ExitStack()
        self.stub_removal_flow()
        self.patches.enter_context(mock.patch("installer.addons.uninstall_addon", side_effect=lambda ctx, aid, **kwargs: results[aid]))
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["--addon", "noop", "--addon", "known", "--addon", "gone", "--addon", "kept"])
        self.assertEqual(rc, 1)
        self.assertIn("[WARN] Addon gone: not installed (nothing to remove)", out)
        self.assertIn("[WARN] Addon kept: uninstall left items for the human user to review", out)
        self.assertIn("[OK] 2 addon(s) removed.", out)
        self.assertEqual(self.calls.count("resume_pending_uninstalls"), 1)
        self.assertNotIn("run_full_uninstall", self.calls)
        self.assertNotIn("install_hooks", self.calls)
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["--addon", "gone"])
        self.assertEqual(rc, 1)
        self.assertIn("[INFO] No addon targets to remove.", out)

    def test_no_arguments_runs_the_full_uninstall(self):
        self.stub_removal_flow()
        self.assertEqual(lifecycle.uninstall(self.ctx, []), 0)
        self.assertEqual(self.calls[-1:], ["run_full_uninstall"])
        self.assertNotIn("resume_pending_uninstalls", self.calls)

    def test_bare_addon_ids_are_promoted(self):
        # uninstall.sh:66-79, 303-312
        self.stub_removal_flow()
        addons_dir = self.ghost / "addons" / "claude"
        addons_dir.mkdir(parents=True)
        (addons_dir / "noop.json").write_text("{}", encoding="utf-8")
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["noop"])
        self.assertEqual(rc, 0)
        self.assertIn("[OK] 1 addon(s) removed.", out)
        self.assertNotIn("run_full_uninstall", self.calls)

    def test_selected_skill_removal_flow(self):
        # uninstall.sh:360-438
        self.stub_removal_flow()
        self.patches.enter_context(mock.patch("installer.addons.dependents_rc", side_effect=lambda ctx, s: {"alpha": 2, "one": 3}.get(s, 0)))
        removed_paths = []
        def remove(ctx, label, path, **kwargs):
            if kwargs.get("apply_changes", True):
                removed_paths.append((label, Path(path)))
                return {"action": "removed"}
            return {"action": "would-remove"}
        self.patches.enter_context(mock.patch("installer.transaction.remove_installed_target",
                                              side_effect=remove))
        self.patches.enter_context(mock.patch("installer.selection.has_managed_installs", return_value=False))
        dropped = self.stub("installer.source.drop_unfinished_choices")
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["alpha", "fam"])
        self.assertEqual(rc, 1)
        self.assertEqual(dropped.mock_calls, [mock.call("claude", ["two", "_shared"])])
        self.assertIn("[INFO] Removing selected skills...", out)
        self.assertIn("[WARN] Skipping alpha: an installed addon depends on it (use --force to override)", out)
        self.assertIn("[WARN] Dependency check failed for one; preserving its installed target", out)
        self.assertEqual(removed_paths, [("two", self.ctx.skills_dir / "two"), ("_shared", self.ctx.skills_dir / "_shared")])
        self.assertIn("[OK] 3 item(s) removed.", out)
        self.assertEqual([c for c in self.calls if c in ("guard_gateway_removal",
                                                         "remove_claude_bootstrap_if_unused", "install_hooks")],
                         ["guard_gateway_removal", "install_hooks", "remove_claude_bootstrap_if_unused"])

    def test_force_skips_dependency_checks_and_hooks_stay_when_skills_remain(self):
        self.stub_removal_flow()
        self.patches.enter_context(mock.patch("installer.selection.has_managed_installs", return_value=True))
        self.patches.enter_context(mock.patch("installer.hosts.remove_claude_bootstrap_if_unused", return_value=False))
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["--force", "alpha"])
        self.assertEqual(rc, 0)
        self.assertNotIn("dependents_rc", self.calls)
        self.assertNotIn("install_hooks", self.calls)
        self.assertIn("[OK] 1 item(s) removed.", out)
        self.assertIn("[INFO] Managed skills remain; keeping hooks installed.", out)

    def test_gateway_guard_and_hook_failures(self):
        self.stub_removal_flow()
        self.patches.enter_context(mock.patch("installer.transaction.guard_gateway_removal", return_value=2))
        self.assertEqual(lifecycle.uninstall(self.ctx, ["alpha"]), 2)
        self.assertNotIn("install_hooks", self.calls)
        self.patches.enter_context(mock.patch("installer.transaction.guard_gateway_removal", return_value=0))
        self.patches.enter_context(mock.patch("installer.selection.has_managed_installs", return_value=False))
        self.patches.enter_context(mock.patch("installer.hosts.install_hooks", return_value=hook_status(action="uninstall", status="error")))
        _, out = self.captured(lambda: self.assertRaises(InstallerExit, lifecycle.uninstall, self.ctx, ["alpha"]))
        self.assertIn("[ERROR] Hook removal failed. Aborting skill removal", out)

    def test_unknown_skill_is_rejected(self):
        self.stub_removal_flow()
        _, out = self.captured(lambda: self.assertRaises(InstallerExit, lifecycle.uninstall, self.ctx, ["nope"]))
        self.assertIn("[ERROR] Skill not found: nope", out)

    def test_nothing_removed_message(self):
        self.stub_removal_flow()
        self.patches.enter_context(mock.patch("installer.transaction.remove_installed_target", return_value={"action": "missing"}))
        self.patches.enter_context(mock.patch("installer.hosts.remove_claude_bootstrap_if_unused", return_value=False))
        self.patches.enter_context(mock.patch("installer.selection.has_managed_installs", return_value=True))
        dropped = self.stub("installer.source.drop_unfinished_choices")
        rc, out = self.captured(lifecycle.uninstall, self.ctx, ["alpha"])
        self.assertEqual(rc, 0)
        self.assertIn("[INFO] No skills to remove.", out)
        # An unfinished installation can still add a skill that is not installed.
        self.assertEqual(dropped.mock_calls, [mock.call("claude", ["alpha"])])


class FullUninstallTests(LifecycleCase):
    def test_full_uninstall_passes_cleanup_scope_and_failure_status(self):
        runner = FakeRunner()
        runner.respond_to("uninstall_cleanup.py", ToolResult(1))
        dropped = self.stub("installer.source.drop_unfinished_choices")
        with runner.patch():
            self.assertEqual(lifecycle.run_full_uninstall(self.ctx), 1)
        self.assertEqual(dropped.mock_calls, [mock.call("claude")])
        self.assertEqual(runner.tool_calls("uninstall_cleanup.py")[0],
                         ["--platform", "claude", "--install-state-manifest", str(self.ghost / "install-state" / "claude.json"),
                          "--apply"])


class SelectedRemovalOwnershipTests(LifecycleCase):
    def test_home_abbreviated_inventory_requires_the_requested_target_name(self):
        alpha = self.installed('alpha')
        self.inventory('alpha')
        inventory = json.loads(self.state.read_text())
        row = inventory['targets'][0]
        row.update(target_name='another-skill', dest_path='~/' + alpha.relative_to(self.home).as_posix())
        self.state.write_text(json.dumps(inventory))
        rc, output = self.captured(lifecycle.uninstall, self.ctx, ['alpha'])
        self.assertEqual(rc, 1, output)
        self.assertTrue(alpha.exists())
        self.assertEqual(json.loads(self.state.read_text()), inventory)

    def setUp(self):
        super().setUp()
        self.stub("installer.transaction.migrate_record")
        self.stub("installer.addons.resume_pending_uninstalls")
        self.stub("installer.hosts.install_hooks", hook_status(action="uninstall", status="removed"))
        self.stub("installer.hosts.remove_claude_bootstrap_if_unused", False)
        self.patches.enter_context(mock.patch("installer.selection.ALL_SKILLS", ("alpha", "fam")))
        self.dependents = self.patches.enter_context(mock.patch("installer.addons.dependents_rc", return_value=0))
        self.guard = self.patches.enter_context(mock.patch("installer.transaction.guard_gateway_removal", return_value=0))
        self.state = self.ghost / "install-state" / "claude.json"
        self.links = {}

    def installed(self, name, *, linked=False, modified=False):
        from installer_assets import write_ownership_marker
        source = self.source / name if (self.source / name).is_dir() else self.source / "fam" / name
        path = self.ctx.skills_dir / name
        if linked:
            kind = install_transaction._create_directory_link(source, path)
            self.links[path] = (kind, source)
        else:
            shutil.copytree(source, path)
            write_ownership_marker(path, platform="claude", asset_id=name,
                source_repo=str(self.source), source_commit="fixture", install_mode="copy")
            if modified:
                (path / "SKILL.md").write_text("current user change\n", encoding="utf-8")
        return path

    def assert_link_intact(self, path):
        kind, source = self.links[path]
        self.assertEqual(path_entry_kind(path), kind)
        self.assertTrue(path.samefile(source))

    def inventory(self, *names):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        value = dict(schema_version=1, platform="claude", source_root=str(self.source),
            targets=[dict(target_name=name, dest_path=str(self.ctx.skills_dir/name),
                          source_path=str(self.source/name if (self.source/name).is_dir() else self.source/'fam'/name),
                          install_mode="copy") for name in names])
        self.state.write_text(json.dumps(value), encoding="utf-8")

    def removal_screen(self, scope, locale):
        import uninstall_cleanup
        with mock.patch.dict(os.environ, {'GHOST_ALICE_INSTALL_LOCALE': locale}):
            quiet(self.home)
            if scope == 'selected':
                return self.captured(lifecycle.uninstall, self.ctx, ['alpha'])
            with mock.patch('installer.gateway_participant.removal',
                    side_effect=lambda *args, **kwargs: dict(kind='context-gateway', action='missing')):
                return self.captured(uninstall_cleanup.main, ['--platform', 'claude', '--apply',
                    '--install-state-manifest', str(self.state), '--report-path', str(self.home / 'removal.json')])

    def test_target_failure_prints_the_cause_on_both_removal_screens(self):
        import uninstall_cleanup
        target = self.installed('alpha')
        self.inventory('alpha')
        remove_path = uninstall_cleanup._remove_path
        def deny_target(path):
            if path == target:
                raise PermissionError('target busy')
            return remove_path(path)
        for scope in ('full', 'selected'):
            for locale, failure, diagnostic in (
                    ('en', f'Removal incomplete for {target.as_posix()}.', 'Diagnostic details:'),
                    ('ko', f'다음 항목의 제거를 마치지 못했습니다: {target.as_posix()}.', '진단 상세:')):
                with self.subTest(scope=scope, locale=locale), \
                        mock.patch.object(uninstall_cleanup, '_remove_path', side_effect=deny_target):
                    code, output = self.removal_screen(scope, locale)
                    self.assertEqual(code, 1, output)
                    self.assertTrue((target / 'SKILL.md').is_file())
                    self.assertIn('target-removal-failed', output)
                    self.assertIn(failure, output)
                    self.assertIn(diagnostic, output)
                    self.assertIn('target busy', output)

    def test_failed_selected_reference_release_reports_the_absent_file(self):
        target = self.installed('alpha')
        self.inventory('alpha')
        with mock.patch('uninstall_cleanup.release_target_records', side_effect=OSError('inventory busy')):
            code, output = self.removal_screen('selected', 'en')
        self.assertEqual(code, 1, output)
        self.assertFalse(target.exists())
        self.assertIn(f'Installation path already absent: {target.as_posix()}', output)
        self.assertIn('target-record-cleanup-failed', output)
        self.assertIn('inventory busy', output)

    def test_permission_review_keeps_the_grant_and_explains_it_on_both_removal_screens(self):
        from install_hooks import uninstall_hook
        self.stub('installer.hosts.install_hooks', side_effect=lambda ctx, action, platform, **kwargs:
                  uninstall_hook(platform, **kwargs))
        settings = self.home / '.claude/settings.json'
        settings.write_text(json.dumps({'permissions': {'allow': ['Skill(alpha)']}}))
        receipt = self.ghost / 'addon-permissions/claude-v2.json'
        receipt.parent.mkdir()
        receipt.write_bytes(b'{')
        for scope in ('full', 'selected'):
            for locale, kept, failure in (
                    ('en', f'Retained installation item: {settings}', 'Removal incomplete for'),
                    ('ko', f'남긴 설치 항목: {settings}', '다음 항목의 제거를 마치지 못했습니다')):
                with self.subTest(scope=scope, locale=locale):
                    target = self.installed('alpha')
                    self.inventory('alpha')
                    code, output = self.removal_screen(scope, locale)
                    self.assertEqual(code, 0, output)
                    self.assertFalse(target.exists())
                    self.assertEqual(json.loads(settings.read_text())['permissions']['allow'], ['Skill(alpha)'])
                    self.assertEqual(receipt.read_bytes(), b'{')
                    self.assertIn(kept, output)
                    self.assertIn('permission-attribution-unresolved', output)
                    self.assertIn('Expecting property name', output)
                    self.assertNotIn(failure, output)

    def hook_only_retired_source(self):
        import install_hooks
        import runtime_config
        import sqlite3
        original = (self.source / 'retired-records').resolve()
        destination = (self.ghost / 'session-intent').resolve()
        original.mkdir()
        destination.mkdir()
        (original / 'evidence.txt').write_text('existing source evidence')
        shutil.copy2(original / 'evidence.txt', destination / 'evidence.txt')
        connection = sqlite3.connect(destination / 'ghost-state.sqlite3')
        connection.close()
        value = destination_fixture(self.home, owned_root=str(self.home.parent), platform_dir=str(self.home / '.claude'),
            skills_dir=str(self.ctx.skills_dir), ghost_root=str(self.ghost), ledger_root=str(original),
            runtime_shared_dir=str(self.ghost / 'runtime' / '_shared'))
        self.assertEqual(self.captured(install_hooks.install_hook, 'claude', destination=value)[0].legacy_status,
                         'installed')
        runtime_config.save_config({'install_locations': {'claude': dict(value, ledger_root=str(destination))},
                                    'retired_ledger_roots': [str(original)]})
        return original, destination

    def test_personal_slots_and_private_shared_survive_even_with_force(self):
        for name in ("alpha", "_shared"):
            path = self.ctx.skills_dir/name
            path.mkdir()
            (path/'personal.txt').write_text(name, encoding="utf-8")
        rc, _ = self.captured(lifecycle.uninstall, self.ctx, ["--force", "alpha"])
        self.assertEqual(rc, 1)
        for name in ("alpha", "_shared"):
            self.assertEqual((self.ctx.skills_dir/name/'personal.txt').read_text(), name)
        self.assertFalse(any(call.args[1] for call in self.guard.call_args_list))

    def test_family_checks_exact_leaves_and_preserves_dependency_or_unknown(self):
        one, two = self.installed("one"), self.installed("two")
        self.dependents.side_effect = lambda ctx, name: {"one": 2, "two": 3}.get(name, 0)
        rc, _ = self.captured(lifecycle.uninstall, self.ctx, ["fam"])
        self.assertEqual(rc, 1)
        self.assertEqual([call.args[1] for call in self.dependents.call_args_list], ["fam", "one", "two"])
        self.assertTrue(one.exists())
        self.assertTrue(two.exists())

    def test_family_dependency_preserves_all_leaves(self):
        one, two = self.installed("one"), self.installed("two")
        self.dependents.side_effect = lambda ctx, name: 2 if name == "fam" else 0
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["fam"])[0], 1)
        self.assertEqual([call.args[1] for call in self.dependents.call_args_list].count("fam"), 1)
        self.assertTrue(one.exists())
        self.assertTrue(two.exists())

    def test_all_actual_deletions_reach_gateway_before_any_leaf_changes(self):
        alpha, shared = self.installed("alpha", linked=True), self.installed("_shared", linked=True)
        def refuse(ctx, targets):
            self.assert_link_intact(alpha)
            self.assert_link_intact(shared)
            self.assertEqual(set(targets), {alpha, shared})
            return 3
        self.guard.side_effect = refuse
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 3)
        self.assert_link_intact(alpha)
        self.assert_link_intact(shared)

    def test_known_record_hold_precedes_gateway_detachment(self):
        self.installed('alpha')
        self.installed('_shared', linked=True)
        self.inventory('alpha', '_shared')
        self.hook_only_retired_source()
        code, _ = self.captured(lifecycle.uninstall, self.ctx, ['alpha'])
        self.assertEqual(code, 1)
        self.guard.assert_not_called()

    def test_failed_last_skill_hook_detach_preserves_files_and_inventory(self):
        alpha, shared = self.installed('alpha'), self.installed('_shared', linked=True)
        self.inventory('alpha', '_shared')
        original = self.state.read_bytes()
        with mock.patch('installer.hosts.install_hooks',
                        return_value=hook_status(action='uninstall', status='error')):
            self.assertRaises(InstallerExit, lifecycle.uninstall, self.ctx, ['alpha'])
        self.assertTrue((alpha / 'SKILL.md').is_file())
        self.assert_link_intact(shared)
        self.assertEqual(self.state.read_bytes(), original)

    def test_last_skill_hook_detach_observes_intact_files_and_preserves_later_cleanup_scope(self):
        import content_digest
        import install_hooks
        from installer import hosts, transaction
        alpha, shared = self.installed('alpha'), self.installed('_shared', linked=True)
        self.inventory('alpha', '_shared')
        original, destination = self.hook_only_retired_source()
        journal = install_transaction.Journal.begin(dict(ghost_root=str(self.ghost), host='installer'), [])
        journal.data['source_cleanup'] = dict(path=str(original), destination=str(destination),
                                              baseline=content_digest.state(original, include_generated=True))
        journal.mark('done')
        def detach(*args, **kwargs):
            self.assertTrue((alpha / 'SKILL.md').is_file())
            self.assert_link_intact(shared)
            return install_hooks.uninstall_hook('claude', **kwargs)
        with mock.patch('installer.hosts.install_hooks', side_effect=detach):
            self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ['alpha'])[0], 0)
        self.assertFalse(alpha.exists())
        self.assertFalse(os.path.lexists(shared))
        self.assertTrue(original.is_dir(), 'Selected removal must not clean up A')
        self.assertEqual(install_hooks.installed_hook_ledger_roots('claude'), set())
        with mock.patch.object(hosts, 'observe_writers', side_effect=lambda requested: {
                host: hosts.WriterObservation('running', pids=(43210,)) for host in requested}):
            with self.assertRaisesRegex(install_transaction.InstallTransactionError, 'claude writer running'):
                install_transaction.cleanup_completed(self.ghost, record_source_cleanup=transaction.cleanup_record_source)
        self.assertEqual((original / 'evidence.txt').read_text(), 'existing source evidence')
        with mock.patch.object(hosts, 'observe_writers', side_effect=lambda requested, **kwargs: {
                host: hosts.WriterObservation('absent') for host in requested}):
            self.assertEqual(install_transaction.cleanup_completed(self.ghost,
                record_source_cleanup=transaction.cleanup_record_source), ())
        self.assertFalse(original.exists())
        self.assertEqual((destination / 'evidence.txt').read_text(), 'existing source evidence')

    def test_last_skill_preserves_hook_and_files_when_source_observation_cannot_be_saved(self):
        alpha, shared = self.installed('alpha'), self.installed('_shared', linked=True)
        self.inventory('alpha', '_shared')
        original, _ = self.hook_only_retired_source()
        settings = self.home / '.claude' / 'settings.json'
        before = settings.read_bytes(), self.state.read_bytes()
        with mock.patch('installer.hosts.install_hooks', side_effect=AssertionError('source reference would be lost')):
            code, output = self.captured(lifecycle.uninstall, self.ctx, ['alpha'])
        self.assertEqual(code, 1)
        self.assertIn(str(original), output)
        self.assertIn('No completed cleanup journal', output)
        self.assertEqual((settings.read_bytes(), self.state.read_bytes()), before)
        self.assertTrue((alpha / 'SKILL.md').is_file())
        self.assert_link_intact(shared)

    def test_managed_link_and_modified_copy_remove_without_losing_earlier_backup(self):
        alpha = self.installed("alpha", linked=True)
        one = self.installed("one", modified=True)
        self.installed("two")
        backup = self.ghost/'uninstall-backup'/'claude'/'one'
        backup.mkdir(parents=True)
        (backup/'SKILL.md').write_text("earlier user change\n", encoding="utf-8")
        rc, _ = self.captured(lifecycle.uninstall, self.ctx, ["alpha", "fam"])
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.lexists(alpha))
        self.assertFalse(one.exists())
        self.assertTrue((self.source/'alpha'/'SKILL.md').exists())
        self.assertEqual((backup/'SKILL.md').read_text(), "earlier user change\n")
        copies = [path.read_text() for path in backup.parent.glob('one*/SKILL.md')]
        self.assertIn("current user change\n", copies)

    def test_successful_selected_removal_prunes_only_removed_current_targets(self):
        alpha, one = self.installed("alpha"), self.installed("one")
        self.inventory("alpha", "one")
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 0)
        self.assertFalse(alpha.exists())
        self.assertTrue(one.exists())
        self.assertEqual([row['target_name'] for row in json.loads(self.state.read_text())['targets']], ['one'])

    def test_other_host_reference_preserves_target_and_releases_current_inventory(self):
        alpha = self.installed("alpha")
        self.inventory("alpha")
        other = self.state.with_name('codex.json')
        other.write_text(json.dumps(dict(platform='codex', source_root=str(self.source), targets=[
            dict(target_name='alpha', dest_path=str(alpha), install_mode='copy')])))
        other_bytes = other.read_bytes()
        dropped = self.patches.enter_context(mock.patch('installer.source.drop_unfinished_choices'))
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 0)
        self.assertEqual(dropped.mock_calls, [mock.call('claude', ['alpha', '_shared'])])
        self.assertTrue(alpha.exists())
        self.assertEqual(json.loads(self.state.read_text())['targets'], [])
        self.assertEqual(other.read_bytes(), other_bytes)
        self.assertNotIn(alpha, self.guard.call_args.args[1])
        self.assertFalse(lifecycle.selection.has_managed_installs(self.ctx.skills_dir, 'claude'))

    def recorded_removal_with_collector(self, name='alpha', *, shared=False):
        import content_digest
        import installed_payload
        checkout = Path(__file__).resolve().parents[1]
        companion_source = self.source/'merge-companion'
        companion_source.mkdir()
        (companion_source/'SKILL.md').write_text('---\nname: merge-companion\n---\nCompanion fixture\n')
        install_transaction._create_directory_link(checkout/'merge-companion'/'scripts', companion_source/'scripts')
        self.patches.enter_context(mock.patch('installer.selection.ALL_SKILLS', ('alpha', 'fam', 'merge-companion')))
        target, one = self.installed(name), self.installed('one')
        self.inventory(name, 'one')
        original_files = {p.relative_to(target): p.read_bytes() for p in target.rglob('*') if p.is_file()}
        entry = dict(name=name, kind='skill', mode='copy', provider='core', source=str(self.source/name),
            source_commit='fixture', baseline='recorded', installed_at='2026-10-02T00:00:00Z',
            used_by=['claude', 'codex'] if shared else ['claude'], files=content_digest.tree(target))
        installed_payload.update(self.ghost, {'targets': {str(target): entry}})
        snapshot = self.ghost/'pending-merges'/'claude'/'snapshot.json'
        snapshot.parent.mkdir(parents=True)
        hashes = {str(target/'SKILL.md'): '0'*64,
                  str(one/'SKILL.md'): content_digest.tree(one)['SKILL.md'].removeprefix('sha256:')}
        snapshot.write_text(json.dumps(dict(version=2, platform='claude', captured_at='2026-10-01T00:00:00Z',
            files=hashes, file_records={path: dict(path=path, sha256=digest,
                relative_path=str(Path(path).relative_to(self.ctx.skills_dir))) for path, digest in hashes.items()})))
        manifest = snapshot.with_name('manifest.json')
        manifest.write_text(json.dumps(dict(version=1, entries=[])))
        collector = companion_source/'scripts/diff_collector_cli.py'

        def collect():
            result = subprocess.run([sys.executable, str(collector), '--snapshot', str(snapshot),
                '--pending', str(snapshot.parent), '--manifest', str(manifest), '--platform', 'claude',
                '--skills-dir', str(self.ctx.skills_dir), '--install-record-root', str(self.ghost)],
                cwd=self.source, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(manifest.read_text())['entries'], [])

        # The newer recorded placement must supersede the deliberately older snapshot.
        collect()
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, [name])[0], 0)
        remaining = installed_payload.read(self.ghost)['targets']
        if shared:
            self.assertEqual({p.relative_to(target): p.read_bytes() for p in target.rglob('*') if p.is_file()}, original_files)
            self.assertEqual(remaining[str(target)], dict(entry, used_by=['codex']))
        else:
            self.assertFalse(target.exists())
            self.assertNotIn(str(target), remaining)
        self.assertEqual(set(json.loads(snapshot.read_text())['files']), {str(one/'SKILL.md')})
        self.assertEqual(set(json.loads(snapshot.read_text())['file_records']), {str(one/'SKILL.md')})
        self.assertEqual([r['target_name'] for r in json.loads(self.state.read_text())['targets']], ['one'])
        # Both CLI helpers run from the checkout after the installed companion itself is gone.
        collect()

    def test_payload_reference_and_snapshot_are_released_before_inventory(self):
        self.recorded_removal_with_collector(shared=True)

    def test_recorded_target_removal_does_not_reappear_in_diff_manifest(self):
        self.recorded_removal_with_collector()

    def test_merge_companion_removal_keeps_checkout_record_cleanup_and_diff_collection_available(self):
        self.recorded_removal_with_collector('merge-companion')

    def test_target_appearing_after_absent_preview_is_not_deleted(self):
        self.inventory("alpha")
        def appeared(ctx, targets):
            self.assertEqual(targets, [])
            self.installed("alpha")
            return 0
        self.guard.side_effect = appeared
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 1)
        self.assertTrue((self.ctx.skills_dir/'alpha/SKILL.md').exists())
        self.assertEqual(json.loads(self.state.read_text())['targets'][0]['target_name'], 'alpha')

    def test_shared_remains_when_a_leaf_changes_after_preview(self):
        alpha, shared = self.installed("alpha"), self.installed("_shared", linked=True)
        def changed(ctx, targets):
            (alpha/'.ghost-alice-install.json').unlink()
            return 0
        self.guard.side_effect = changed
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 1)
        self.assertTrue(alpha.exists())
        self.assert_link_intact(shared)

    def test_private_shared_survives_removal_of_the_last_managed_leaf(self):
        self.installed("alpha")
        shared = self.ctx.skills_dir/'_shared'
        shared.mkdir()
        (shared/'personal.txt').write_text('private support', encoding='utf-8')
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 1)
        self.assertEqual((shared/'personal.txt').read_text(), 'private support')
        self.assertNotIn(shared, self.guard.call_args.args[1])

    def test_invalid_copy_marker_preserves_bytes_and_inventory(self):
        alpha = self.installed("alpha")
        self.inventory("alpha")
        marker = alpha/'.ghost-alice-install.json'
        data = json.loads(marker.read_text())
        data.pop('content_hashes')
        marker.write_text(json.dumps(data))
        before = (alpha/'SKILL.md').read_bytes()
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ["alpha"])[0], 1)
        self.assertEqual((alpha/'SKILL.md').read_bytes(), before)
        self.assertEqual(len(json.loads(self.state.read_text())['targets']), 1)

    def test_force_removes_managed_family_leaves_without_dependency_query(self):
        self.installed('one')
        self.installed('two')
        self.dependents.return_value = 2
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ['--force', 'fam'])[0], 0)
        self.dependents.assert_not_called()
        self.assertFalse((self.ctx.skills_dir/'one').exists())
        self.assertFalse((self.ctx.skills_dir/'two').exists())

    def test_intentionally_absent_target_leaves_current_inventory(self):
        self.inventory('alpha')
        self.assertEqual(self.captured(lifecycle.uninstall, self.ctx, ['alpha'])[0], 0)
        self.assertEqual(json.loads(self.state.read_text())['targets'], [])

    def test_last_managed_leaf_removes_owned_shared_and_prunes_both(self):
        import runtime_config
        records = self.home / 'unknown-source-records'
        records.mkdir()
        (records / 'evidence.txt').write_text('work history')
        runtime_config.save_config({'install_locations': {'claude': {'ledger_root': str(records)}}})
        config_before = runtime_config.config_path().read_bytes()
        alpha = self.installed('alpha', linked=True)
        shared = self.installed('_shared', linked=True)
        self.inventory('alpha', '_shared')
        code, output = self.captured(lifecycle.uninstall, self.ctx, ['alpha'])
        self.assertEqual(code, 0)
        self.assertIn(str(records), output)
        self.assertNotIn('did not move', output)
        self.assertEqual((records / 'evidence.txt').read_text(), 'work history')
        self.assertEqual(runtime_config.config_path().read_bytes(), config_before)
        self.assertEqual(set(self.guard.call_args.args[1]), {alpha, shared})
        self.assertFalse(os.path.lexists(alpha))
        self.assertFalse(os.path.lexists(shared))
        self.assertTrue((self.source/'_shared').is_dir())
        self.assertEqual(json.loads(self.state.read_text())['targets'], [])


class RecordedInventoryRetentionTests(LifecycleCase):
    def remove_selected(self, *, old_child_present):
        import install_hooks
        from installer_assets import write_ownership_marker
        from installer import hosts

        self.stub("installer.transaction.migrate_record")
        self.stub("installer.addons.resume_pending_uninstalls")
        self.stub("installer.addons.dependents_rc", 0)
        self.stub("installer.transaction.guard_gateway_removal", 0)
        self.patches.enter_context(mock.patch("installer.selection.ALL_SKILLS", ("alpha", "fam")))
        # Keep real configuration effects while using the fixture's selected source tree.
        self.patches.enter_context(mock.patch.object(hosts, "install_hooks",
            side_effect=lambda ctx, action, platform, **kwargs: install_hooks.uninstall_hook(platform, **kwargs)))
        checkout = Path(__file__).resolve().parents[1]
        shutil.copy2(checkout / "_shared" / "global_rule_blocks.py", self.source / "_shared" / "global_rule_blocks.py")
        targets = []
        for name, source in (("alpha", self.source / "alpha"), ("_shared", self.source / "_shared"),
                             ("one", self.source / "fam" / "one")):
            path = self.ctx.skills_dir / name
            if name != "one" or old_child_present:
                shutil.copytree(source, path)
                write_ownership_marker(path, platform="claude", asset_id=name, source_repo=str(self.source),
                                       source_commit="fixture", install_mode="copy")
            targets.append(dict(target_name=name, source_path=str(source), dest_path=str(path), install_mode="copy"))
        shutil.rmtree(self.source / "fam" / "one")
        state = self.ghost / "install-state" / "claude.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps(dict(schema_version=1, platform="claude", source_root=str(self.source), targets=targets)))
        bootstrap = self.home / ".claude" / "CLAUDE.md"
        bootstrap.write_text("# Ghost-ALICE Claude Bootstrap\nmanaged rules\n", encoding="utf-8")
        settings = self.home / ".claude" / "settings.json"
        owned_entry = install_hooks._platform_session_intent_entry("claude", "UserPromptSubmit")
        settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [owned_entry]}}))
        result, _ = self.captured(lifecycle.uninstall, self.ctx, ["alpha"])
        self.assertEqual(result, 0)
        self.assertFalse((self.ctx.skills_dir / "alpha").exists())
        actual = dict(old_child=(self.ctx.skills_dir / "one").exists(),
                      shared=(self.ctx.skills_dir / "_shared").exists(), bootstrap=bootstrap.exists(),
                      hooks=any(json.loads(settings.read_text()).get("hooks", {}).values()))
        self.assertEqual(actual, dict.fromkeys(actual, old_child_present))
        self.assertTrue((self.source / "alpha" / "SKILL.md").is_file())
        return json.loads(state.read_text())

    def test_source_removed_installed_child_keeps_shared_hooks_and_bootstrap(self):
        state = self.remove_selected(old_child_present=True)
        self.assertEqual({row["target_name"] for row in state["targets"]}, {"one", "_shared"})

    def test_missing_recorded_child_does_not_keep_shared_hooks_or_bootstrap(self):
        state = self.remove_selected(old_child_present=False)
        self.assertEqual({row["target_name"] for row in state["targets"]}, {"one"})


class RepairTests(LifecycleCase):
    def setUp(self):
        super().setUp()
        self.stub("installer.transaction.migrate_record")

    def record_selection(self, ctx, *skills):
        import installed_payload
        installed_payload.update(self.ghost, {"installer": {"commit": "abc123def"}, "targets": {
            (ctx.skills_dir / name).as_posix(): dict(name=name, kind="support" if name == "_shared" else "skill",
                provider="core", mode="copy", baseline="recorded", used_by=[ctx.platform])
            for name in ("_shared", *skills)}})

    def test_repair_migrates_earlier_records_before_its_first_publish(self):
        # Repair publishes like install, so the first command that writes the install record migrates first.
        self.stub("installer.transaction.migrate_record", side_effect=lambda ctx: self.record_selection(ctx, "task-router"))
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.copy_target", True)
        self.stub("installer.addons.repair_missing", (0, 0))
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        rc, _ = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls[:3], ["migrate_record", "install_shared", "copy_target"])

    def test_recorded_leaf_skills_must_exist_before_any_repair_placement(self):
        # A recorded leaf may have disappeared or become a family since the installation.
        self.record_selection(self.ctx, "alpha", "fam", "missing-skill")
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.copy_target", True)
        self.assert_stopped("fam", "missing-skill", self.source)
        self.assertNotIn("install_shared", self.calls)

    def test_repair_uses_recorded_destinations_through_a_settings_alias(self):
        from dataclasses import replace
        import installed_payload
        self.record_selection(self.ctx, "alpha")
        expected = installed_payload.read(self.ghost)["targets"]
        alias = self.home / "settings-alias"
        install_transaction._create_directory_link(self.ctx.skills_dir.parent, alias)
        ctx = replace(self.ctx, skills_dir=alias / "skills")
        rc, out = self.captured(lifecycle.run_repair, ctx)
        self.assertEqual(rc, 0, out)
        for name in ("_shared/encoding_guard.py", "alpha/SKILL.md"):
            self.assertTrue((ctx.skills_dir / name).is_file(), out)
        self.assertEqual(set(installed_payload.read(self.ghost)["targets"]), set(expected))

    def test_file_in_recorded_support_slot_stops_skill_repair_and_keeps_its_bytes(self):
        self.record_selection(self.ctx, "alpha")
        shared = self.ctx.skills_dir / "_shared"
        shared.write_bytes(b"foreign bytes")
        self.assert_stopped(shared)
        self.assertEqual(shared.read_bytes(), b"foreign bytes")
        self.assertFalse((self.ctx.skills_dir / "alpha").exists())

    def test_repair_reprovisions_missing_and_keeps_occupied_targets(self):
        self.record_selection(self.ctx, "task-router", "writing-plans")
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        (self.source / "coding-convention" / "writing-plans").mkdir(parents=True)
        (self.source / "coding-convention" / "writing-plans" / "SKILL.md").write_text("x", encoding="utf-8")
        (self.ctx.skills_dir / "writing-plans").mkdir()
        (self.ctx.skills_dir / "_shared").mkdir()
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.link_or_copy", 0)
        copied = self.stub("installer.transaction.copy_target", True)
        self.stub("installer.addons.repair_missing", (0, 0))
        clean = {"_shared": True, "writing-plans": False}
        self.patches.enter_context(mock.patch("installer.preservation.is_clean_managed_target",
                                              side_effect=lambda ctx, name, path, **kwargs: clean[name]))
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 0)
        self.assertIn("[INFO] Installer repair for claude: re-provisioning missing managed targets...", out)
        self.assertIn("[OK] repair: re-provisioned task-router", out)
        self.assertIn("[WARN] repair: writing-plans is occupied and not cleanly managed; left untouched", out)
        self.assertIn("[OK] Repair complete for claude: 1 re-provisioned, 1 left untouched", out)
        self.assertNotIn("install_shared", self.calls)
        self.assertEqual(self.calls.count("copy_target"), 1)
        self.assertEqual(copied.call_args.kwargs, {"repair_from": self.source})
        self.assertNotIn("link_or_copy", self.calls)

    def test_repair_restores_missing_shared_and_uses_copies_for_codex(self):
        ctx = make_context(self.home, "codex")
        self.record_selection(ctx, "task-router")
        ctx.skills_dir.mkdir(parents=True)
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.link_or_copy", 0)
        self.stub("installer.transaction.copy_target", True)
        self.stub("installer.addons.repair_missing", (0, 0))
        rc, out = self.captured(lifecycle.run_repair, ctx)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls.count("install_shared"), 1)
        self.assertEqual(self.calls.count("copy_target"), 1)
        self.assertNotIn("link_or_copy", self.calls)
        self.assertIn("[OK] Repair complete for codex: 2 re-provisioned, 0 left untouched", out)

    def assert_stopped(self, *named):
        """The repair of Claude restores nothing, and its message names `named`."""
        for language in ("en", "ko"):
            self.calls.clear()
            with mock.patch.dict(os.environ, {"GHOST_ALICE_INSTALL_LOCALE": language}):
                quiet(self.home)
                rc, out = self.captured(lifecycle.run_repair, self.ctx)
            self.assertEqual(rc, 1, out)
            self.assertEqual(bool(re.search("[\uac00-\ud7a3]", out)), language == "ko", out)
            for text in named:
                self.assertIn(str(text), out)
            self.assertNotIn("Repair complete", out)
            self.assertNotIn("copy_target", self.calls)

    def test_repair_stops_when_no_record_identifies_what_is_installed(self):
        import installed_payload
        self.stub("installer.addons.repair_missing", (0, 0))
        inventory = self.ghost / "install-state/claude.json"
        inventory.parent.mkdir(parents=True)
        command = locations.package_command(runner.REPO_ROOT, "--platform", "claude")
        with self.subTest("no record"):
            self.assert_stopped(command)
        # An earlier installer left this file after a failed installation.
        inventory.write_text(json.dumps({"partial_failure": True}), encoding="utf-8")
        with self.subTest("a failed installation"):
            self.assert_stopped(command)
        installed_payload.update(self.ghost, {"targets": {}})
        with self.subTest("a record without targets"):
            self.assert_stopped(command)
        # The gateway registration alone writes such a record: it names no installer, and the host has no inventory.
        inventory.unlink()
        with self.subTest("a record without an installer"):
            self.assert_stopped(command)
        inventory.write_text(json.dumps({"partial_failure": True}), encoding="utf-8")
        self.record_selection(make_context(self.home, "codex"), "alpha")
        with self.subTest("a record of another host"):
            self.assert_stopped(command)
        with self.subTest("a host without an installation"):
            inventory.unlink()
            rc, out = self.captured(lifecycle.run_repair, self.ctx)
            self.assertEqual(rc, 0, out)
            self.assertIn("[OK] Repair complete for claude: 0 re-provisioned, 0 left untouched", out)

    def test_repair_migrates_no_record_while_an_inventory_cannot_be_read(self):
        self.stub("installer.addons.repair_missing", (0, 0))
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.migrate_record", side_effect=migrate_record)
        folder = self.ghost / "install-state"
        folder.mkdir(parents=True)
        for host in locations.PLATFORMS:
            inventory = folder / f"{host}.json"
            for content in (b"{broken", b"\xff", b'{"targets": {}}', None):
                with self.subTest(host=host, content=content):
                    if content is None:  # A folder in its place cannot be read as a file.
                        inventory.unlink()
                        inventory.mkdir()
                    else:
                        inventory.write_bytes(content)
                    self.assert_stopped(inventory, locations.package_command(runner.REPO_ROOT, "--platform", host))
                    self.assertIsNone(lifecycle.installed_payload.read(self.ghost))
            inventory.rmdir()
        with self.subTest("a file that is no inventory"):
            (folder / "claude-registry-health.json").write_text("[]", encoding="utf-8")
            self.assertIsNone(self.captured(migrate_record, self.ctx)[0])
            self.assertIsNone(lifecycle.installed_payload.read(self.ghost))
            self.record_selection(self.ctx)
            rc, out = self.captured(lifecycle.run_repair, self.ctx)
            self.assertEqual(rc, 0, out)
        with self.subTest("a current record"):
            inventory.write_bytes(b"{broken")
            rc, out = self.captured(lifecycle.run_repair, self.ctx)
            self.assertEqual(rc, 0, out)

    def test_repair_restores_no_skill_without_the_shared_folder_that_it_needs(self):
        import installed_payload
        self.stub("installer.addons.repair_missing", (0, 0))
        self.stub("installer.transaction.copy_target", True)
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        installed_payload.update(self.ghost, {"targets": {(self.ctx.skills_dir / "task-router").as_posix(): dict(
            name="task-router", kind="skill", provider="core", mode="copy", baseline="recorded", used_by=["claude"])}})
        shared = self.ctx.skills_dir / "_shared"
        self.assert_stopped(shared, locations.package_command(runner.REPO_ROOT, "--platform", "claude", "task-router"))
        # A file at the support path is kept, and the repair says that it restored no support folder.
        shared.write_text("a file of the user")
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual((rc, self.calls.count("copy_target")), (1, 0), out)
        self.assertIn(lifecycle.report.message("repair_shared_occupied", path=shared), out)
        self.assertEqual(shared.read_text(), "a file of the user")
        shared.unlink()
        shared.mkdir()
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual((rc, self.calls.count("copy_target")), (0, 1), out)

    def test_repair_under_another_settings_folder_names_the_folder_of_the_installation(self):
        import dataclasses
        installed = dataclasses.replace(self.ctx, skills_dir=self.home / "first-settings" / "skills")
        self.record_selection(installed, "task-router")
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.copy_target", True)
        self.stub("installer.addons.repair_missing", (0, 0))
        # The record names the host's skills in another folder: the repair places nothing here and names that folder.
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual((rc, self.calls.count("copy_target"), self.calls.count("install_shared")), (1, 0, 0), out)
        self.assertIn(lifecycle.report.message("repair_other_folder", host="claude", recorded=installed.skills_dir,
                                               current=self.ctx.skills_dir), out)
        self.assertEqual(list(self.ctx.skills_dir.iterdir()), [])
        # With the settings of the installation the repair restores the skill there.
        installed.skills_dir.mkdir(parents=True)
        rc, out = self.captured(lifecycle.run_repair, installed)
        self.assertEqual((rc, self.calls.count("copy_target"), self.calls.count("install_shared")), (0, 1, 1), out)

    def test_repair_leaves_an_uninstalled_host_empty(self):
        self.record_selection(make_context(self.home, "codex"), "task-router")
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        rc, _ = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 0)
        self.assertEqual(list(self.ctx.skills_dir.iterdir()), [])

    def test_repair_propagates_a_shared_placement_failure(self):
        # A missing `_shared` that cannot be re-provisioned is a failed repair, not a repaired target.
        self.record_selection(self.ctx)
        self.stub("installer.transaction.install_shared", 3)
        self.stub("installer.transaction.link_or_copy", 0)
        self.stub("installer.addons.repair_missing", (0, 0))
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 3)
        self.assertEqual(self.calls.count("install_shared"), 1)
        self.assertIn("[ERROR] repair: _shared could not be re-provisioned", out)
        self.assertNotIn("Repair complete", out)
        self.assertNotIn("repair_missing", self.calls)

    def test_repair_reports_the_context_gateway_like_the_install(self):
        # The same `Context gateway:` line as the install, from the same report: here a loaded service that the
        # install record does not name, which the repair neither stops nor starts.
        reg = gateway_testing.registered_home(self, self.home, service=False, lock=False)
        agent = self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        agent.parent.mkdir(parents=True, exist_ok=True)
        agent.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": [
            sys.executable, "-B", str(reg.program), "--config", str(reg.state_path)]}))
        effects = gateway_testing.FakeEffects(self.home, running=True, agent=agent)
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.link_or_copy", 0)
        self.stub("installer.addons.repair_missing", (0, 0))
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch("context_gateway_install._effects", return_value=effects):
            rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 0)
        self.assertIn("[WARN] Context gateway: a loaded service runs from the runtime without an install record entry; "
                      "register it with bash install.sh gateway --codex-dir <dir> --ledger-root <dir> --state-dir <dir> "
                      "--launch-agent <plist>, which restarts it\n", out)
        self.assertLess(out.index("Repair complete"), out.index("Context gateway:"))
        self.assertEqual(effects.service_calls(), [])

    def test_repair_failures(self):
        self.record_selection(self.ctx, "task-router")
        (self.ctx.skills_dir / "_shared").mkdir()
        self.stub("installer.transaction.install_shared", 0)
        self.stub("installer.transaction.link_or_copy", 0)
        self.stub("installer.preservation.is_clean_managed_target", False)
        self.stub("installer.addons.repair_missing", None)
        (self.source / "task-router").mkdir()
        (self.source / "task-router" / "SKILL.md").write_text("x", encoding="utf-8")
        self.stub("installer.transaction.copy_target", True)
        rc, out = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 1)
        self.assertIn("[WARN] repair: _shared is occupied and not cleanly managed; left untouched", out)
        self.assertIn("repair_missing", self.calls)
        self.assertNotIn("Repair complete", out)
        self.patches.enter_context(mock.patch("installer.transaction.copy_target", return_value=False))
        rc, _ = self.captured(lifecycle.run_repair, self.ctx)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()

"""installer.addons: addon sources, manifests and the addon entry points the installer drives.

Expected texts and arguments come from install.sh:203-213, installer_lib/targets.sh:28-148,
installer_lib/uninstall.sh:50-79, 110-140, 269-281, 457-478 and installer_lib/install.sh:612-638, 665-675, 766-781.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from installer import addons  # noqa: E402
from installer.runner import InstallerExit, ToolResult  # noqa: E402
from installer.selection import ALL_SKILLS, Target  # noqa: E402
from installer_testing import FakeRunner, make_context, make_source, quiet, use_source  # noqa: E402


class AddonCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.source = make_source(root / "src")
        self.enterContext(use_source(self.source))
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}, clear=False)
        self.env.start()
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GHOST_ALICE_GHOST_ROOT", "GHOST_ALICE_ADDON_SOURCE_CACHE_DIR"):
            os.environ.pop(key, None)
        quiet(self.home)
        self.runner = FakeRunner()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def context(self, platform="claude", **options):
        return make_context(self.home, platform, **options)

    @staticmethod
    def captured(fn, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()


class SourceTests(AddonCase):

    def test_git_url_detection(self):
        # targets.sh:28-34
        for url in ("http://x/y.git", "https://x/y.git", "ssh://git@x/y", "file:///tmp/repo", "git@github.com:a/b.git"):
            self.assertTrue(addons.source_is_git_url(url), url)
        for path in ("/tmp/addons", "./ghost-alice-addons", "gitlab.com/x", "git@"):
            self.assertFalse(addons.source_is_git_url(path), path)

    def test_selected_ref(self):
        # targets.sh:36-46
        self.assertEqual(addons.selected_ref([]), "")
        self.assertEqual(addons.selected_ref(["v1"]), "v1")
        _, out = self.captured(lambda: self.assertRaises(InstallerExit, addons.selected_ref, ["v1", "v2"]))
        self.assertIn("[ERROR] --addon-tag accepts one branch/tag for git URL addon sources", out)

    def test_cache_key(self):
        # targets.sh:55-61
        expected = hashlib.sha256(b"https://x/y.git\0v1").hexdigest()[:24]
        self.assertEqual(addons.source_cache_key("https://x/y.git", "v1"), expected)
        self.assertEqual(len(addons.source_cache_key("a", "")), 24)

    def test_clone_git_source(self):
        # targets.sh:64-94
        cache = self.home / ".ghost-alice" / "addon-source-cache"
        key = addons.source_cache_key("https://x/y.git", "v1")

        def clone(script, argv, kwargs):
            Path(argv[-1]).mkdir(parents=True)
            (Path(argv[-1]) / "addons-manifest.json").write_text("{}", encoding="utf-8")
            return ToolResult(0)

        self.runner.respond(lambda s, a: s == "command" and a[:2] == ["git", "clone"], clone)
        with self.runner.patch():
            dest, out = self.captured(addons.clone_git_source, "https://x/y.git", "v1")
        self.assertEqual(dest, cache / key)
        self.assertTrue((dest / "addons-manifest.json").is_file())
        self.assertFalse(Path(f"{dest}.tmp.{os.getpid()}").exists())
        self.assertIn("[INFO] Cloning addon source: https://x/y.git (v1)", out)
        self.assertEqual(self.runner.commands()[0],
                         ["git", "clone", "--quiet", "--depth", "1", "--branch", "v1", "https://x/y.git", f"{dest}.tmp.{os.getpid()}"])
        runner = FakeRunner()
        runner.respond(lambda s, a: s == "command", ToolResult(128))
        with runner.patch():
            _, out = self.captured(lambda: self.assertRaises(InstallerExit, addons.clone_git_source, "https://x/z.git", ""))
        self.assertIn("[INFO] Cloning addon source: https://x/z.git\n", out)
        self.assertIn("[ERROR] Addon source clone failed: https://x/z.git", out)
        self.assertEqual(runner.commands()[0][:6], ["git", "clone", "--quiet", "--depth", "1", "https://x/z.git"])

    def test_prepare_sources(self):
        # targets.sh:96-121
        ctx = self.context(addon_sources=["/tmp/local-addon"])
        with self.runner.patch():
            addons.prepare_sources(ctx)
        self.assertEqual(ctx.addon_sources, ["/tmp/local-addon"])
        self.assertTrue(ctx.addon_sources_prepared)
        self.assertEqual(self.runner.calls, [])
        tagged = self.context(addon_sources=["/tmp/local-addon"], addon_tags=["v1"])
        with self.runner.patch():
            _, out = self.captured(lambda: self.assertRaises(InstallerExit, addons.prepare_sources, tagged))
        self.assertIn("[ERROR] --addon-tag can only be used with git URL addon sources; check out local sources yourself", out)
        skipped = self.context(addon_sources=["https://x/y.git"], addon_skip=True)
        with self.runner.patch():
            addons.prepare_sources(skipped)
        self.assertTrue(skipped.addon_sources_prepared)
        self.assertEqual(skipped.addon_sources, ["https://x/y.git"])
        cached = self.home / "cache" / "key"
        with mock.patch("installer.addons.clone_git_source", return_value=cached) as clone:
            git = self.context(addon_sources=["https://x/y.git", "/tmp/local"], addon_tags=["v1"])
            self.captured(lambda: self.assertRaises(InstallerExit, addons.prepare_sources, git))
        clone.assert_called_once_with("https://x/y.git", "v1")
        with mock.patch("installer.addons.clone_git_source", return_value=cached):
            git = self.context(addon_sources=["https://x/y.git"], addon_tags=["v1"])
            addons.prepare_sources(git)
            addons.prepare_sources(git)
        self.assertEqual(git.addon_sources, [str(cached)])


class HeldAddonTests(AddonCase):
    def test_unreadable_host_registration_stops_reinstall_and_names_the_file(self):
        directory = addons.locations.addons_dir("codex")
        directory.mkdir(parents=True)
        sidecar = directory / "one.json"
        sidecar.write_text("broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"codex[/\\]one\.json"):
            addons.held_ids(self.context(), ["codex"])

    def test_an_unreadable_registry_directory_cannot_mean_no_addons(self):
        directory = addons.locations.addons_dir("codex")
        directory.parent.mkdir(parents=True)
        directory.write_text("not a directory", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "codex"):
            addons.held_ids(self.context(), ["codex"])

    def test_a_host_keeps_the_addon_ids_that_its_registry_names(self):
        ctx = self.context(addon_sources=["/saved/a", "/saved/b"])
        supplied = {"/saved/a": ["first", "second"], "/saved/b": ["third"]}
        held = {"claude": ["first", "unrelated"], "codex": []}

        def targets(host):
            (source,) = host.addon_sources
            return [Target(name, Path(source) / name, name) for name in supplied[source]]

        def registrations(*, addons_dir):
            return [{"addon_id": addon_id} for addon_id in held[Path(addons_dir).name]], []

        with mock.patch("installer.addons.collect_addon_targets", side_effect=targets), \
                mock.patch("addon_registry.scan_records", side_effect=registrations):
            # One addon of a source with two addons stays alone; a host that holds none receives none.
            self.assertEqual(addons.held_ids(ctx, ["claude", "codex"]), {"claude": {"/saved/a": ["first"]}, "codex": {}})
            held["codex"] = ["third", "second"]
            self.assertEqual(addons.held_ids(ctx, ["claude", "codex"]),
                             {"claude": {"/saved/a": ["first"]}, "codex": {"/saved/a": ["second"], "/saved/b": ["third"]}})

    def test_the_addon_tool_receives_the_addon_ids_of_the_host(self):
        ctx = self.context(addon_sources=["/saved/a"])
        self.assertEqual(addons.selection_args(ctx.addon_sources, ctx.addon_ids, "--source"), ["--source", "/saved/a"])
        ctx.addon_ids = ["first", "second"]
        self.assertEqual(addons.selection_args(ctx.addon_sources, ctx.addon_ids, "--source"), ["--source", "/saved/a", "--addon-id", "first", "--addon-id", "second"])


class ManifestTests(AddonCase):
    def test_collect_addon_targets(self):
        # targets.sh:123-148 with --format json
        self.assertEqual(addons.collect_addon_targets(self.context()), [])
        self.assertEqual(addons.collect_addon_targets(self.context(addon_sources=["/a"], addon_skip=True)), [])
        payload = {"target_count": 1, "targets": [{"name": "noop", "source": "/a/skills/noop", "addon_id": "noop",
                                                   "origin": "addon:noop"}]}
        self.runner.respond_to("addon_installer.py", ToolResult(0, json.dumps(payload), ""))
        ctx = self.context("codex", addon_sources=["/a"])
        with self.runner.patch():
            targets = addons.collect_addon_targets(ctx)
        self.assertEqual(targets, [Target("noop", Path("/a/skills/noop"), "noop")])
        args = self.runner.tool_calls("addon_installer.py")[0]
        self.assertEqual(args[:2], ["--source", "/a"])
        self.assertEqual(args[-4:], ["--platform", "codex", "--format", "json"])
        core = [args[i + 1] for i, token in enumerate(args) if token == "--core-skill"]
        self.assertEqual(core[:3], list(ALL_SKILLS[:3]))
        self.assertIn("alpha", core) if "alpha" in ALL_SKILLS else self.assertNotIn("alpha", core)
        failing = FakeRunner()
        failing.respond_to("addon_installer.py", ToolResult(1, "", "addon manifest error: manifest not found\n"))
        with failing.patch():
            _, out = self.captured(lambda: self.assertRaises(InstallerExit, addons.collect_addon_targets, ctx))
        self.assertIn("addon manifest error: manifest not found", out)

    def test_list_addons(self):
        # uninstall.sh:110-140
        _, out = self.captured(addons.list_addons, self.context(addon_skip=True))
        self.assertIn("[INFO] Addon installation is disabled (--addon-skip)", out)
        rc, out = self.captured(addons.list_addons, self.context())
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR] --list-addons requires --addon-source", out)
        with self.runner.patch():
            rc = addons.list_addons(self.context(addon_sources=["/a"]))
        self.assertEqual(rc, 0)
        args = self.runner.tool_calls("addon_installer.py")[0]
        self.assertEqual(args[-4:], ["--platform", "claude", "--format", "text"])

    def test_write_sidecars(self):
        # install.sh:612-638
        self.assertTrue(addons.write_sidecars(self.context(), self.home / "skills"))
        ctx = self.context("codex", addon_sources=["/a", "/b"])
        with self.runner.patch():
            ok, out = self.captured(addons.write_sidecars, ctx, ctx.skills_dir)
        self.assertTrue(ok)
        self.assertIn("[INFO] Addon sidecars written", out)
        args = self.runner.tool_calls("addon_installer.py")[0]
        self.assertEqual(args[:5], ["write-sidecars", "--source", "/a", "--source", "/b"])
        self.assertEqual(args[args.index("--platform") + 1], "codex")
        self.assertEqual(args[args.index("--addons-dir") + 1], str(self.home / ".ghost-alice" / "addons" / "codex"))
        self.assertEqual(args[args.index("--skills-dir") + 1], str(ctx.skills_dir))
        self.assertRegex(args[args.index("--installed-at") + 1], r"^\d{4}-\d{2}-\d{2}T")
        self.assertEqual(args[args.index("--claude-commands-dir") + 1], str(self.home / ".claude" / "commands"))
        self.assertEqual(args[args.index("--resources-dir") + 1], str(self.home / ".ghost-alice" / "resources" / "codex"))
        failing = FakeRunner()
        failing.respond_to("addon_installer.py", ToolResult(1))
        with failing.patch():
            ok, out = self.captured(addons.write_sidecars, ctx, ctx.skills_dir)
        self.assertFalse(ok)
        self.assertIn("[ERROR] Addon sidecar write failed; aborting install", out)

    def test_migration_excludes_nested_core_and_preserves_existing_addon_and_unknown_target(self):
        import addon_migration
        from installer import selection
        state = self.home / '.ghost-alice/install-state/claude.json'
        sidecars = self.home / '.ghost-alice/addons/claude'
        ctx = self.context('claude')
        addons.migrate_state_once(ctx)
        self.assertFalse(sidecars.exists())
        state.parent.mkdir(parents=True)
        peer = dict(target_name='peer', addon_id='peer', dest_path='/installed/peer',
                    source_path='/source/peer', install_mode='copy', target_tree_hash='hash')
        state.write_text(json.dumps({'targets': [peer]}))
        addon_migration.run_migration(platform='claude', install_state_path=state, addons_dir=sidecars,
                                     core_skill_names=[], installed_at='original')
        original = (sidecars / 'peer.json').read_bytes()
        state.write_text(json.dumps({'targets': [peer, {'target_name': 'one'}, {'target_name': 'two'},
                                                {'target_name': 'mystery'}]}))
        def execute(script, *args, **kwargs):
            self.assertEqual(script, '_shared/addon_migration.py')
            return ToolResult(addon_migration.main(list(args)), '', '')
        with mock.patch.object(selection, 'ALL_SKILLS', ('alpha', 'fam')), \
             mock.patch('installer.runner.run_tool', side_effect=execute):
            addons.migrate_state_once(ctx)
        report = json.loads((sidecars / '_migration-report.json').read_text())
        self.assertEqual([row['target_name'] for row in report['unresolved_targets']], ['mystery'])
        self.assertEqual((sidecars / 'peer.json').read_bytes(), original)

    def test_repair_missing(self):
        # install.sh:665-675
        ctx = self.context("claude")
        with self.runner.patch():
            self.assertEqual(addons.repair_missing(ctx), (0, 0))
        self.assertEqual(self.runner.calls, [])
        (self.home / ".ghost-alice" / "addons" / "claude").mkdir(parents=True)
        self.runner.respond_to("addon_installer.py", ToolResult(0, json.dumps({
            "repaired": [{"name": "placed"}], "kept": [{"name": "kept"}], "errors": []}), ""))
        with self.runner.patch():
            self.assertEqual(addons.repair_missing(ctx), (1, 1))
        args = self.runner.tool_calls("addon_installer.py")[0]
        self.assertEqual(args[:3], ["repair-missing", "--platform", "claude"])
        self.assertEqual(args[args.index("--skills-dir") + 1], str(ctx.skills_dir))

    def test_an_unreadable_addon_record_reports_its_filename_and_reason(self):
        ctx = self.context("claude")
        folder = self.home / ".ghost-alice/addons/claude"
        folder.mkdir(parents=True)
        (folder / "broken.json").write_text("{invalid")
        with mock.patch("installer.runner.REPO_ROOT", Path(__file__).resolve().parents[1]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            result = addons.repair_missing(ctx)
        self.assertFalse(result)
        self.assertIn("broken.json", output.getvalue())


class UninstallHelperTests(AddonCase):
    def test_resume_pending_uninstalls(self):
        ctx = self.context("codex")
        addons.resume_pending_uninstalls(ctx)
        log = self.home / '.ghost-alice/addon-resume.log'
        self.assertFalse(log.exists())
        directory = self.home / '.ghost-alice/addons/codex'
        directory.mkdir(parents=True)
        completed = directory / 'gone.json.removing'
        completed.write_text('{}')
        pending = directory / 'bad.json.removing'
        pending.write_text('{}')
        (directory / 'bad.json').write_text('{')
        addons.resume_pending_uninstalls(ctx)
        results = json.loads(log.read_text())['resumed']
        self.assertEqual({row['addon_id']: row['status'] for row in results},
                         {'gone': 'resumed-noop', 'bad': 'error'})
        self.assertFalse(completed.exists())
        self.assertTrue(pending.exists())
        self.assertEqual((directory / 'bad.json').read_text(), '{')

    def test_uninstall_addon_and_dependents(self):
        ctx = self.context("claude")
        code, output = self.captured(addons.uninstall_addon, ctx, 'noop')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)['status'], 'not-found')
        sidecar = self.home / '.ghost-alice/addons/claude/noop.json'
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text('{')
        code, output = self.captured(addons.uninstall_addon, ctx, 'noop')
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output)['status'], 'error')
        self.assertEqual(sidecar.read_text(), '{')
        self.runner.respond(lambda s, a: "--dependents" in a, ToolResult(2))
        with self.runner.patch():
            self.assertEqual(addons.dependents_rc(ctx, "task-router"), 2)
        [dependents] = self.runner.tool_calls("addon_uninstall.py")
        self.assertEqual(dependents, ["--dependents", "task-router", "--addons-dir",
                                      str(self.home / ".ghost-alice" / "addons" / "claude")])

    def test_installed_ids_and_promotion(self):
        # uninstall.sh:50-79
        addons_dir = self.home / ".ghost-alice" / "addons" / "claude"
        addons_dir.mkdir(parents=True)
        (addons_dir / "noop.json").write_text("{}", encoding="utf-8")
        (addons_dir / "half.json.removing").write_text("{}", encoding="utf-8")
        self.assertTrue(addons.installed_addon_id("noop", addons_dir))
        self.assertTrue(addons.installed_addon_id("half", addons_dir))
        self.assertFalse(addons.installed_addon_id("other", addons_dir))
        self.assertFalse(addons.installed_addon_id("Bad", addons_dir))
        ctx = self.context("claude")
        addon_ids, skills = addons.promote_bare_installed_addon_ids(ctx, ["alpha", "noop", "fam", "noop", "other"])
        self.assertEqual(addon_ids, ["noop"])
        self.assertEqual(skills, ["alpha", "fam", "other"])


if __name__ == "__main__":
    unittest.main()

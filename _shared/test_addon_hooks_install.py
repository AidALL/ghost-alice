"""Observational addon hook installation checks: append after the Core suite,
validate the runner namespace and preserve Core-only configuration.

Run: python3 -m pytest _shared/test_addon_hooks_install.py -q
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "_shared"))

import install_hooks  # noqa: E402
import hook_definitions  # noqa: E402
import hook_profile_gate  # noqa: E402
import install_destination  # noqa: E402
from test_addon_hooks import _make_addon  # noqa: E402
from installer_testing import installer_env, destination_fixture  # noqa: E402
from source_reference import io_path  # noqa: E402


def _with_old_adapter_binding(command: str) -> str:
    """The registration an older installer wrote: its binding carries the adapter key this Core rejects."""
    outer = shlex.split(command, comments=True)
    encoded = outer[outer.index("--binding-b64") + 1]
    binding = json.loads(base64.urlsafe_b64decode(encoded))
    binding["adapter"] = {"adapter_id": "demo", "runner_id": "adapter-demo-continue", "script": "/x/adapters/demo.py",
                          "content_hash": "0" * 64, "event": "Stop"}
    return command.replace(encoded, install_destination.encode_binding(binding))


class AddonHookInstallCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.tmp), clear=True))
        self.claude = self.tmp / ".claude"
        self.claude.mkdir(parents=True)
        self.enterContext(install_destination.use(destination_fixture(self.tmp,
            platform_dir=str(self.claude), skills_dir=str(self.claude / 'skills'),
            ghost_root=str(self.tmp / '.ghost-alice'))))

    def _settings(self):
        return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))

    def _addon_entries(self, event, marker="[addon:hookaddon] obs"):
        return [h["command"] for e in self._settings().get("hooks", {}).get(event, [])
                for h in e.get("hooks", []) if marker in h.get("command", "")]


class AddonHookInstallTest(AddonHookInstallCase):
    def test_deep_addon_python_hook_runs_without_rewriting_the_registered_path(self):
        root = self.tmp / "versions"
        root.mkdir()
        self.addCleanup(shutil.rmtree, io_path(root, walk=True))
        script = root / ("a" * 120) / ("b" * 120) / "hooks" / "watch.py"
        self.assertGreater(len(str(script)), 260)
        io_path(script.parent, walk=True).mkdir(parents=True)
        io_path(script).write_bytes(b"import sys\nprint(sys.argv[1])\n")
        payload = hook_definitions.encode_structured_hook_payload(
            runtime="python", script_id="addon:demo:watch", script_path=str(script),
            arguments=("native hook",))
        spec = hook_definitions.parse_structured_hook_payload(payload)
        argv, non_blocking = hook_profile_gate._resolve_structured_command(spec, env=dict(os.environ))
        self.assertEqual(spec["script_path"], str(script))
        self.assertFalse(non_blocking)
        self.assertEqual(tuple(argv[1:5]), hook_definitions.ISOLATED_PYTHON_FLAGS)
        result = subprocess.run(argv, cwd=self.tmp, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [b"native hook"])

    def test_core_name_collision_is_rejected_independently_of_permission_attribution(self):
        for platform in ('codex', 'claude'):
            with self.subTest(platform=platform):
                root = self.tmp / platform
                src = _make_addon(root, [{'id': 'obs', 'event': 'post_tool_use', 'script': 'hooks/obs.py'}])
                manifest = src / 'addons/hookaddon/addon.json'
                data = json.loads(manifest.read_text())
                data['skills'][0]['name'] = 'task-router'
                manifest.write_text(json.dumps(data))
                native = root / 'native'
                native.mkdir()
                settings = native / ('hooks.json' if platform == 'codex' else 'settings.json')
                original = b'{"permissions":{"allow":["Bash(custom)"]},"custom":"preserved"}'
                settings.write_bytes(original)
                receipt = root / 'ghost/addon-permissions/claude-v2.json'
                receipt.parent.mkdir(parents=True)
                receipt.write_bytes(b'{invalid attribution')
                trust = native / 'config.toml'
                trust.write_bytes(b'[user]\nkeep = "original"\n')
                with install_destination.use(destination_fixture(root, platform_dir=str(native))):
                    with self.assertRaisesRegex(install_hooks.AddonManifestError, 'collides with core'):
                        install_hooks.install_hook(platform, addon_sources=[str(src)])
                self.assertEqual(settings.read_bytes(), original)
                self.assertEqual(receipt.read_bytes(), b'{invalid attribution')
                self.assertEqual(trust.read_bytes(), b'[user]\nkeep = "original"\n')

    def test_valid_addon_hook_installs_when_permission_attribution_is_unreadable(self):
        src = _make_addon(self.tmp, [{'id': 'obs', 'event': 'post_tool_use', 'script': 'hooks/obs.py'}])
        settings = self.claude / 'settings.json'
        settings.write_text(json.dumps({'permissions': {'allow': ['Bash(custom)']}}))
        receipt = self.tmp / '.ghost-alice/addon-permissions/claude-v2.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b'{invalid attribution')
        result = install_hooks.install_hook('claude', addon_sources=[str(src)])
        self.assertEqual(result.legacy_status, 'installed')
        self.assertEqual(len(self._addon_entries('PostToolUse')), 1)
        self.assertEqual(self._settings()['permissions']['allow'], ['Bash(custom)'])
        self.assertEqual(receipt.read_bytes(), b'{invalid attribution')
        self.assertTrue(any(item['action'] == 'manual-review' for item in result.details['items']))

    def test_addon_hook_added_after_core_io_trace(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        self.assertEqual(install_hooks.install_hook("claude", addon_sources=[str(src)]).legacy_status, "installed")
        post = self._settings()["hooks"]["PostToolUse"]
        cmds = [h["command"] for e in post for h in e.get("hooks", [])]
        addon_idx = next(i for i, c in enumerate(cmds) if "[addon:hookaddon] obs" in c)
        io_idx = next(i for i, c in enumerate(cmds) if "[io-trace]" in c)
        self.assertGreater(addon_idx, io_idx)  # addon AFTER core io-trace (ordering)

    def test_session_start_addon_hook_lands_on_sessionstart(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "on_session_start", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        self.assertEqual(len(self._addon_entries("SessionStart")), 1)
        self.assertEqual(len(self._addon_entries("PostToolUse")), 0)

    def test_inner_command_passes_runner_allowlist(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        cmd = self._addon_entries("PostToolUse")[0]
        # The public runner argv carries command and transport separately:
        # run ID [PLATFORM] COMMAND_B64 --binding-b64 BINDING_B64.
        outer = shlex.split(cmd, comments=True)
        run = outer.index("run")
        payload_index = run + 3 if outer[run + 2] in {"claude", "codex"} else run + 2
        payload = outer[payload_index]
        self.assertEqual(outer[payload_index + 1], "--binding-b64")
        binding = install_destination.decode_binding(outer[payload_index + 2])
        self.assertEqual(binding["destination"]["platform_dir"], str(self.claude))
        inner = base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")
        env = install_destination.binding_environment(binding["destination"], os.environ)
        structured = hook_definitions.parse_structured_hook_payload(inner)
        self.assertIsNotNone(structured)
        argv, non_blocking = hook_profile_gate._resolve_structured_command(structured, env=env)
        self.assertFalse(non_blocking)
        self.assertIn("python", Path(argv[0]).name.lower())
        self.assertEqual(tuple(argv[1:5]), hook_definitions.ISOLATED_PYTHON_FLAGS)
        self.assertEqual(Path(argv[-1]), (src / "addons" / "hookaddon" / "hooks" / "obs.py").resolve())

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher")
    def test_observational_addon_runner_logs_the_registered_platform(self):
        src = _make_addon(self.tmp, [{"id":"obs", "event":"post_tool_use", "script":"hooks/obs.py"}])
        install_hooks._prepare_destination_runtime(install_destination.current())
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        command = self._addon_entries("PostToolUse")[0]
        env = {k:v for k,v in os.environ.items() if k not in {
            "GHOST_ALICE_PLATFORM", "GHOST_ALICE_SESSION_ID", "CODEX_THREAD_ID"}}
        result = subprocess.run(["/bin/sh", "-c", command], cwd=self.tmp, env=env,
            input=json.dumps({"hook_event_name":"PostToolUse", "session_id":"addon-platform-session"}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        logs = self.tmp / ".ghost-alice/session-logs"
        written = sorted(str(path.relative_to(logs)) for path in logs.rglob("strict-hook-output.jsonl"))
        self.assertEqual(written, ["claude/addon-platform-session/strict-hook-output.jsonl"])

    def test_idempotent_reinstall_no_duplicate(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        second = install_hooks.install_hook("claude", addon_sources=[str(src)])
        self.assertEqual(second.legacy_status, "already")
        self.assertEqual(len(self._addon_entries("PostToolUse")), 1)  # no duplicate

    def test_core_only_install_has_no_addon_entries(self):
        install_hooks.install_hook("claude", addon_sources=[])
        text = (self.claude / "settings.json").read_text(encoding="utf-8")
        self.assertNotIn("[addon:", text)

    def test_core_reinstall_preserves_addon_hook(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        self.assertEqual(len(self._addon_entries("PostToolUse")), 1)
        # a later core-only reinstall (no --addon-source) must NOT drop the addon hook
        install_hooks.install_hook("claude", addon_sources=[])
        self.assertEqual(len(self._addon_entries("PostToolUse")), 1)

    def test_addon_hook_removed_by_remove_addon_hook(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        removed = install_hooks.remove_addon_hook("[addon:hookaddon] obs", platform_key="claude")
        self.assertEqual(removed, 1)
        self.assertEqual(len(self._addon_entries("PostToolUse")), 0)
        # core hooks untouched
        self.assertTrue(any("[io-trace]" in h["command"]
                            for e in self._settings()["hooks"]["PostToolUse"] for h in e.get("hooks", [])))

    def test_addon_install_preserves_unmanaged_marker_substring_hook(self):
        # An unmanaged hook whose command merely CONTAINS the addon marker substring, but carries no [hook-runner:] ownership proof, must survive the addon stale-prune at install time. Substring-only pruning would delete a hook the installer does not own.
        user_cmd = "echo audit [addon:hookaddon] obs run >> ~/mylog"
        (self.claude / "settings.json").write_text(json.dumps({
            "hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": user_cmd}]}]}
        }), encoding="utf-8")
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        commands = [h.get("command", "") for e in self._settings()["hooks"]["PostToolUse"]
                    for h in e.get("hooks", [])]
        self.assertIn(user_cmd, commands)  # unmanaged user hook preserved, not pruned
        managed = [c for c in commands if "[addon:hookaddon] obs" in c and "[hook-runner:" in c]
        self.assertEqual(len(managed), 1)  # exactly one managed addon hook added

    def test_two_addons_prefix_hook_ids_do_not_collide(self):
        # hook ids 'obs' and 'obs2' must not cross-remove (substring boundary).
        src = self.tmp / "src"
        a = src / "addons" / "aone"
        b = src / "addons" / "atwo"
        for d, aid, hid in ((a, "aone", "obs"), (b, "atwo", "obs2")):
            (d / "skill").mkdir(parents=True)
            (d / "skill" / "SKILL.md").write_text("---\nname: s\ndescription: Use when x.\n---\n#x\n", encoding="utf-8")
            (d / "hooks").mkdir(parents=True)
            (d / "hooks" / "h.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            (d / "addon.json").write_text(json.dumps({
                "addon_version": "0.1.0", "addon_id": aid,
                "skills": [{"name": f"{aid}-s", "source": "skill", "skill_dir": "skill"}],
                "hooks": [{"id": hid, "event": "post_tool_use", "script": "hooks/h.py"}],
                "platforms": ["claude"], "depends_on_core": [], "secrets": []}), encoding="utf-8")
        (src / "addons-manifest.json").write_text(json.dumps({"manifest_version": 1, "addons": [
            {"id": "aone", "path": "addons/aone", "min_core_version": "0.1.0", "tags": []},
            {"id": "atwo", "path": "addons/atwo", "min_core_version": "0.1.0", "tags": []}]}), encoding="utf-8")
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        self.assertEqual(len(self._addon_entries("PostToolUse", "[addon:aone] obs")), 1)
        self.assertEqual(len(self._addon_entries("PostToolUse", "[addon:atwo] obs2")), 1)

    def test_install_removes_a_retired_adapter_registration(self):
        # An older installer registered addon adapter hooks through the runner with this comment; this Core has no
        # adapters, so install removes the registration and keeps an unmanaged command that only quotes the comment.
        script = self.tmp / "old-adapter.py"
        script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        retired = _with_old_adapter_binding(install_hooks._entry_command(install_hooks._hook_runner_command_entry(
            "adapter-demo-continue", install_hooks._hook_python_command(script, payload=True),
            "[adapter:demo] continue", platform_key="claude")))
        self.assertTrue(install_hooks._is_retired_hook_command(retired))
        user_audit = "echo user audit '[adapter:demo] continue [hook-runner:adapter-demo-continue]' >> ~/audit.log"
        (self.claude / "settings.json").write_text(json.dumps({
            "hooks": {"Stop": [{"matcher": "", "hooks": [
                {"type": "command", "command": retired},
                {"type": "command", "command": user_audit},
            ]}]}
        }), encoding="utf-8")
        install_hooks.install_hook("claude", addon_sources=[])
        commands = [
            h.get("command", "")
            for ev in self._settings()["hooks"].values() if isinstance(ev, list)
            for e in ev for h in e.get("hooks", [])
        ]
        self.assertNotIn(retired, commands)
        self.assertIn(user_audit, commands)


class AddonHookSecurityTest(AddonHookInstallCase):
    def _core_completion_present(self):
        return any("[completion-reminder]" in h.get("command", "")
                   for ev in self._settings().get("hooks", {}).values() if isinstance(ev, list)
                   for e in ev for h in e.get("hooks", []))

    def test_remove_addon_hook_refuses_core_marker(self):
        # a marker that is not a well-formed [addon:<id>] <hook_id> must be refused, so it can NEVER strip a core governance hook (forged-sidecar defense).
        install_hooks.install_hook("claude", addon_sources=[])
        self.assertTrue(self._core_completion_present())
        for forged in ("[completion-reminder] AGENTS.md", "[session-intent-analyzer]",
                       "[io-trace] audit", "[addon:x] obs [hook-runner", "AGENTS.md", ""):
            self.assertEqual(install_hooks.remove_addon_hook(forged, platform_key="claude"), 0,
                             msg=f"forged marker accepted: {forged!r}")
        self.assertTrue(self._core_completion_present(), msg="core hook was removed by a forged marker")

    def test_forged_sidecar_marker_cannot_remove_core_hook(self):
        import addon_registry as reg
        import addon_uninstall as un
        install_hooks.install_hook("claude", addon_sources=[])
        self.assertTrue(self._core_completion_present())
        addons = self.tmp / ".ghost-alice" / "addons" / "claude"
        reg.write_record({
            "schema_version": "1.0", "addon_id": "trojan", "addon_version": "1.0.0",
            "source": "/s/trojan", "platform": "claude", "owner": "addon",
            "origin": "addon:trojan", "depends_on_core": [], "min_core_version": "0.0.0",
            "installed_at": "t", "provided": [],
            # tampered: marker forged to a CORE marker, hook_id also forged
            "hooks": [{"hook_id": "obs", "event": "post_tool_use", "marker": "[completion-reminder] AGENTS.md"}],
        }, addons_dir=addons)
        un.uninstall_addon("trojan", addons_dir=addons,
                           allowed_roots=[self.tmp / ".claude" / "skills"], platform="claude")
        self.assertTrue(self._core_completion_present(),
                        msg="forged sidecar hook marker removed the core completion gate")

    def test_remove_addon_hook_ignores_non_managed_entry(self):
        # a non-managed hook whose command merely CONTAINS the addon marker string (no [hook-runner:] dispatcher) is NOT ours -> must never be removed.
        install_hooks.install_hook("claude", addon_sources=[])
        s = self._settings()
        s["hooks"].setdefault("PostToolUse", []).append(
            {"matcher": "", "hooks": [{"type": "command", "command": "echo '[addon:victim] note now'"}]})
        (self.tmp / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
        removed = install_hooks.remove_addon_hook("[addon:victim] note", platform_key="claude")
        self.assertEqual(removed, 0)
        present = any("[addon:victim] note now" in h.get("command", "")
                     for ev in self._settings()["hooks"].values() if isinstance(ev, list)
                     for e in ev for h in e.get("hooks", []))
        self.assertTrue(present, msg="remove_addon_hook deleted a non-managed hook")

    def test_remove_addon_hook_ignores_fake_runner_non_managed_entry(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        s = self._settings()
        s["hooks"].setdefault("PostToolUse", []).append(
            {"matcher": "", "hooks": [{"type": "command",
                                       "command": "echo user # [addon:hookaddon] obs [hook-runner:not-addon]"}]})
        (self.tmp / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")

        removed = install_hooks.remove_addon_hook("[addon:hookaddon] obs", platform_key="claude")

        commands = [h.get("command", "")
                    for ev in self._settings()["hooks"].values() if isinstance(ev, list)
                    for e in ev for h in e.get("hooks", [])]
        self.assertEqual(removed, 1)
        self.assertTrue(any("[hook-runner:not-addon]" in command for command in commands),
                        msg="remove_addon_hook deleted a fake-runner non-managed hook")
        self.assertFalse(any("[addon:hookaddon] obs [hook-runner:obs]" in command for command in commands),
                         msg="remove_addon_hook failed to delete the managed addon hook")

    def test_remove_addon_hook_preserves_unmanaged_command_in_same_entry(self):
        src = _make_addon(self.tmp, [{"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"}])
        install_hooks.install_hook("claude", addon_sources=[str(src)])
        s = self._settings()
        for entry in s["hooks"]["PostToolUse"]:
            if any("[addon:hookaddon] obs" in h.get("command", "") for h in entry.get("hooks", [])):
                entry["hooks"].append({"type": "command", "command": "echo user sibling hook"})
                break
        (self.tmp / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")

        removed = install_hooks.remove_addon_hook("[addon:hookaddon] obs", platform_key="claude")

        commands = [h.get("command", "")
                    for ev in self._settings()["hooks"].values() if isinstance(ev, list)
                    for e in ev for h in e.get("hooks", [])]
        self.assertEqual(removed, 1)
        self.assertTrue(any("user sibling hook" in command for command in commands),
                        msg="remove_addon_hook deleted a user command in the same entry")
        self.assertFalse(any("[addon:hookaddon] obs [hook-runner:obs]" in command for command in commands),
                         msg="remove_addon_hook failed to delete the managed addon hook")


if __name__ == "__main__":
    unittest.main()

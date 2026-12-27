"""A later install removes old Ghost-ALICE registrations and their leftovers.

A registration with a Ghost-ALICE marker, a retired runner id or the managed
runner form belongs to Ghost-ALICE. Hooks of other tools stay unchanged.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tomllib
import unittest
from unittest import mock

import hook_definitions
import install_doctor
import install_hooks
from installer import hosts, report
from test_install_hooks import TempHomeTestCase


def _commands(settings):
    return [hook.get("command", "") for groups in settings.get("hooks", {}).values()
            for group in groups for hook in group.get("hooks", [])]


def _without_hook_state(text):
    """Return config text without hooks.state tables, keeping every other line."""
    kept, skipping = [], False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            skipping = stripped.startswith("[hooks.state.")
        if not skipping:
            kept.append(line)
    return "".join(kept)


class InstalledHookCleanupTests(TempHomeTestCase):
    def test_unreadable_settings_preserve_core_receipt_and_retry_removes_one_occurrence(self):
        import addon_skill_permissions as permissions
        for payload in (b'{', b'\xff', b'[]'):
            with self.subTest(payload=payload):
                settings = self._write_settings('claude', {})
                install_hooks.install_hook('claude')
                valid = self._read_settings('claude')
                valid['permissions']['allow'].append('Skill(task-router)')
                original = json.dumps(valid).encode()
                receipt = permissions._state_path()
                receipt_bytes = receipt.read_bytes()
                settings.write_bytes(payload)
                result = install_hooks.uninstall_hook('claude')
                self.assertEqual(receipt.read_bytes(), receipt_bytes)
                self.assertEqual(settings.read_bytes(), payload)
                self.assertFalse(result.details['hooks_detached'])
                self.assertEqual(result.legacy_status, 'error')
                self.assert_screen_names(settings, result)
                settings.write_bytes(original)
                install_hooks.uninstall_hook('claude')
                self.assertEqual(self._read_settings('claude')['permissions']['allow'], ['Skill(task-router)'])

    def assert_screen_names(self, settings, result):
        """The removal screen shows the settings file that still holds the hooks."""
        lines = [line for item in result.details['items'] for _, line in report.removal_item_lines(item)]
        self.assertTrue(any(str(settings) in line for line in lines), lines)

    def test_a_codex_removal_that_cannot_detach_names_the_hook_settings(self):
        self._create_platform_dir('codex')
        install_hooks.install_hook('codex')
        self._codex_config_toml().write_bytes(b'\xff')
        result = install_hooks.uninstall_hook('codex')
        self.assertEqual((result.legacy_status, result.details['hooks_detached']), ('error', False))
        self.assert_screen_names(self._config_file('codex'), result)
        # The hook file itself cannot be read either.
        self._config_file('codex').write_text('{broken', encoding='utf-8')
        result = install_hooks.uninstall_hook('codex')
        self.assertEqual((result.legacy_status, result.details['settings_state']), ('error', 'unreadable'))
        self.assert_screen_names(self._config_file('codex'), result)

    def test_strict_settings_reader_distinguishes_absence_from_unreadable(self):
        path = self._config_file('claude')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(install_hooks._read_settings(path, strict=True), {})
        with self.subTest('dangling settings symlink'):
            try:
                path.symlink_to(path.with_name('absent-target.json'))
            except OSError as error:
                if getattr(error, 'winerror', None) == 1314:
                    self.skipTest('Windows did not grant file symlink creation')
                raise
            with self.assertRaises(FileNotFoundError):
                install_hooks._read_settings(path, strict=True)
            path.unlink()
        path.write_text('{}')
        import builtins
        original_open = builtins.open
        def deny_settings(file, *args, **kwargs):
            if Path(file) == path:
                raise PermissionError('settings reader denied')
            return original_open(file, *args, **kwargs)
        with mock.patch('builtins.open', side_effect=deny_settings):
            with self.assertRaises(PermissionError):
                install_hooks._read_settings(path, strict=True)
        self.assertFalse(path.with_suffix('.json.corrupt-bak').exists())

    def test_failed_permission_save_restores_settings_without_new_removal_authority(self):
        import addon_skill_permissions as permissions
        for existing_receipt in (False, True):
            for failure in ('legacy-backup', 'receipt-publish'):
                with self.subTest(existing_receipt=existing_receipt, failure=failure):
                    settings = self._write_settings('claude', {'permissions': {'allow': ['Skill(pilot)', 'Skill(writing-plans)']}})
                    original_settings = settings.read_bytes()
                    runtime = install_hooks.runtime_config.config_path(self.fake_home)
                    runtime.parent.mkdir(parents=True, exist_ok=True)
                    runtime.write_text('{ "agent_visibility": {"profile": "minimal"} }\n')
                    original_runtime = runtime.read_bytes()
                    receipt = permissions._state_path()
                    receipt.parent.mkdir(parents=True, exist_ok=True)
                    legacy = receipt.with_name('claude.json')
                    legacy_bytes = json.dumps({'schema_version': 1, 'settings_file': str(settings.resolve()),
                                               'addons': {'pilot': {'pilot': True}}}).encode()
                    legacy.write_bytes(legacy_bytes)
                    prior_receipt = json.dumps({'schema_version': 2, 'settings_file': str(settings.resolve()),
                                                'addons': {'pilot': {'pilot': True}},
                                                'core': {'writing-plans': True}}).encode() if existing_receipt else None
                    if prior_receipt is None:
                        receipt.unlink(missing_ok=True)
                    else:
                        receipt.write_bytes(prior_receipt)
                    replace = os.replace
                    def fail_selected_operation(source, target):
                        if ((failure == 'legacy-backup' and Path(source) == legacy)
                                or (failure == 'receipt-publish' and Path(target) == receipt)):
                            raise PermissionError(f'injected {failure} failure')
                        return replace(source, target)
                    with mock.patch.object(permissions.os, 'replace', side_effect=fail_selected_operation):
                        with self.assertRaisesRegex(PermissionError, f'injected {failure} failure'):
                            install_hooks.install_hook('claude')
                    self.assertEqual(settings.read_bytes(), original_settings)
                    self.assertEqual(runtime.read_bytes(), original_runtime)
                    self.assertEqual(legacy.read_bytes(), legacy_bytes)
                    self.assertEqual(receipt.read_bytes() if receipt.exists() else None, prior_receipt)
                    self._write_settings('claude', {'permissions': {'allow': ['Skill(pilot)', 'Skill(task-router)']}})
                    install_hooks.uninstall_hook('claude')
                    self.assertEqual(self._read_settings('claude')['permissions']['allow'],
                                     ['Skill(pilot)', 'Skill(task-router)'])

    def test_missing_settings_retires_core_permission_ownership(self):
        for absent in ('file', 'directory'):
            with self.subTest(absent=absent):
                self._write_settings('claude', {})
                install_hooks.install_hook('claude')
                if absent == 'directory':
                    shutil.rmtree(self._config_file('claude').parent)
                else:
                    self._config_file('claude').unlink()
                install_hooks.uninstall_hook('claude')
                self._write_settings('claude', {'permissions': {'allow': ['Skill(task-router)']}})
                install_hooks.install_hook('claude')
                install_hooks.uninstall_hook('claude')
                self.assertEqual(self._read_settings('claude')['permissions']['allow'], ['Skill(task-router)'])

    def retired_forms(self, platform):
        """Every form an older installer wrote for a retired hook: with its marker, or with only its runner id."""
        forms = []
        for hook_id, marker in zip(hook_definitions.RETIRED_CORE_HOOK_IDS, install_hooks.RETIRED_HOOK_MARKERS):
            body = {
                "prompt": "task_router_reminder_hook.py",
                "pending-merge-prompt": "pending_merge_precheck_hook.py",
            }.get(hook_id)
            command = (f"python3 '/old/_shared/{body}' --platform {platform} --internal-b64 eA=="
                       if body else "echo 'Internal instruction: web search first.'")
            forms += [
                install_hooks._hook_runner_command_entry(
                    hook_id, f"{command} # {marker}",
                    marker, platform_key=platform)["hooks"][0],
                {"type": "command", "command": f"{command} # {marker}"},
                {"type": "command", "command":
                    f"python /foreign/hook_profile_gate.py run {hook_id} {platform} eA== # {marker}"},
                install_hooks._hook_runner_command_entry(
                    hook_id, command, "[old-form]", platform_key=platform)["hooks"][0],
            ]
        forms.append({"type": "command", "command": f"echo 'Internal instruction: route the task.' # {install_hooks.HOOK_MARKER}"})
        return forms

    def test_reinstall_removes_every_installed_form_of_retired_hooks(self):
        unmanaged_hook = {"type": "command", "command": "echo unmanaged-hook"}
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                settings = self._read_settings(platform)
                forms = self.retired_forms(platform)
                settings["hooks"]["UserPromptSubmit"].append(
                    {"matcher": "preserved", "custom": 7, "hooks": [*forms, unmanaged_hook]})
                settings["hooks"]["SessionStart"].append({"hooks": forms[:1]})
                self._write_settings(platform, settings)

                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                after = self._read_settings(platform)
                for command in _commands(after):
                    for marker in install_hooks.RETIRED_HOOK_MARKERS:
                        self.assertNotIn(marker, command)
                    for hook_id in hook_definitions.RETIRED_CORE_HOOK_IDS:
                        self.assertFalse(install_hooks._hook_runner_id_match(command, hook_id), command)
                self.assertIn({"matcher": "preserved", "custom": 7, "hooks": [unmanaged_hook]},
                              after["hooks"]["UserPromptSubmit"])
                self.assertTrue(all(group.get("hooks") for groups in after["hooks"].values() for group in groups))
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "already")

    def test_reinstall_removes_hook_groups_without_hooks_on_both_hosts(self):
        unmanaged_stop_hook = {"type": "command", "command": "echo unmanaged-stop"}
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._write_settings(platform, {"hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": []}],
                    "Stop": [{"hooks": []}, {"matcher": "", "hooks": [unmanaged_stop_hook]}, {"matcher": ""}],
                }})
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                hooks = self._read_settings(platform)["hooks"]
                self.assertEqual([(event, group) for event, groups in hooks.items()
                                  for group in groups if not group.get("hooks")], [])
                self.assertIn({"matcher": "", "hooks": [unmanaged_stop_hook]}, hooks["Stop"])

    def test_codex_reinstall_moves_trust_with_handlers_and_drops_orphan_tables(self):
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        hooks_file = self._config_file("codex")
        settings = self._read_settings("codex")
        intake_groups = settings["hooks"]["UserPromptSubmit"]
        unmanaged_hook = {"type": "command", "command": "echo unmanaged-prompt"}
        retired = install_hooks._hook_runner_command_entry(
            "prompt", "python3 /old/_shared/task_router_reminder_hook.py # " + install_hooks.HOOK_MARKER,
            install_hooks.HOOK_MARKER, platform_key="codex")
        settings["hooks"]["UserPromptSubmit"] = [retired, {"hooks": [unmanaged_hook]}, *intake_groups]
        self._write_settings("codex", settings)

        def key(event, group, handler=0):
            return install_hooks._codex_hook_state_key(hooks_file, event, group, handler)

        def table(state_key, *lines):
            return "\n".join([f"[hooks.state.{json.dumps(state_key)}]", *lines]) + "\n"

        unmanaged_hook_hash = install_hooks._codex_command_hook_hash("UserPromptSubmit", {"hooks": [unmanaged_hook]}, unmanaged_hook)
        intake_hash = install_hooks._codex_command_hook_hash(
            "UserPromptSubmit", intake_groups[0], intake_groups[0]["hooks"][0])
        config = self._codex_config_toml()
        config.write_text(_without_hook_state(config.read_text()) + "\n" + "".join([
            table(key("UserPromptSubmit", 0), 'trusted_hash = "retired-reminder"', "enabled = true"),
            table(key("UserPromptSubmit", 1), f'trusted_hash = "{unmanaged_hook_hash}"', "enabled = false"),
            table(key("UserPromptSubmit", 2), f'trusted_hash = "{intake_hash}"', "enabled = true"),
            table(key("Stop", 7), 'trusted_hash = "orphan"', "enabled = true"),
            table("/elsewhere/hooks.json:stop:0:0", 'trusted_hash = "other-file"'),
        ]))

        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        after = self._read_settings("codex")
        self.assertEqual(after["hooks"]["UserPromptSubmit"], [{"hooks": [unmanaged_hook]}, *intake_groups])
        state = tomllib.loads(config.read_text())["hooks"]["state"]
        self.assertEqual(state[key("UserPromptSubmit", 0)], {"trusted_hash": unmanaged_hook_hash, "enabled": False})
        self.assertEqual(state[key("UserPromptSubmit", 1)], {"trusted_hash": intake_hash, "enabled": True})
        self.assertNotIn(key("Stop", 7), state)
        self.assertEqual(state["/elsewhere/hooks.json:stop:0:0"], {"trusted_hash": "other-file"})
        positions = {key(event, g, h) for event, groups in after["hooks"].items()
                     for g, group in enumerate(groups) for h, _ in enumerate(group["hooks"])}
        self.assertLessEqual({k for k in state if k.startswith(str(hooks_file) + ":")}, positions)

    def test_codex_uninstall_drops_ghost_alice_trust_and_moves_unmanaged_hook_trust(self):
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        hooks_file = self._config_file("codex")
        settings = self._read_settings("codex")
        unmanaged_hook = {"type": "command", "command": "echo unmanaged-prompt"}
        settings["hooks"]["UserPromptSubmit"].append({"hooks": [unmanaged_hook]})
        settings["hooks"]["SessionStart"].append({"hooks": self.retired_forms("codex")[:1]})
        self._write_settings("codex", settings)
        unmanaged_hook_state_key = install_hooks._codex_hook_state_key(
            hooks_file, "UserPromptSubmit", len(settings["hooks"]["UserPromptSubmit"]) - 1, 0)
        unmanaged_hook_hash = install_hooks._codex_command_hook_hash("UserPromptSubmit", {"hooks": [unmanaged_hook]}, unmanaged_hook)
        config = self._codex_config_toml()
        config.write_text(config.read_text() + f"\n[hooks.state.{json.dumps(unmanaged_hook_state_key)}]\ntrusted_hash = \"{unmanaged_hook_hash}\"\n")

        self.assertEqual(install_hooks.uninstall_hook("codex").legacy_status, "removed")
        self.assertEqual(_commands(self._read_settings("codex")), ["echo unmanaged-prompt"])
        state = tomllib.loads(config.read_text()).get("hooks", {}).get("state", {})
        self.assertEqual(state, {install_hooks._codex_hook_state_key(hooks_file, "UserPromptSubmit", 0, 0):
                                 {"trusted_hash": unmanaged_hook_hash}})

    def test_codex_trusts_no_retired_marker_command(self):
        for marker in install_hooks.RETIRED_HOOK_MARKERS:
            with self.subTest(marker=marker):
                settings = {"hooks": {"UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": f"echo old # {marker}"}]}]}}
                self.assertEqual(install_hooks._codex_trusted_hook_state_entries(Path("/x/hooks.json"), settings), {})

    def test_doctor_counts_no_retired_marker_command_as_managed(self):
        shared = self._create_runtime_shared_dir()
        for marker in install_hooks.RETIRED_HOOK_MARKERS:
            with self.subTest(marker=marker):
                self.assertEqual(install_doctor._runtime_hook_config_audit([f"echo old # {marker}"], shared),
                                 [{"status": install_doctor.STATUS_ERROR, "name": "managed-hooks",
                                   "kind": "hook-config", "reason": "none-found"}])

    def test_security_scan_marker_copy_matches_the_current_markers(self):
        # The scanner skill runs without _shared, so it keeps a copy; the copy must not drift.
        path = Path(install_hooks.__file__).parents[1] / "agent-security-scan/scripts/scan_agent_security_surface.py"
        spec = importlib.util.spec_from_file_location("scan_agent_security_surface_under_test", path)
        scanner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = scanner
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(scanner)
        self.assertEqual(set(scanner.GHOST_ALICE_HOOK_MARKERS), set(install_hooks.GHOST_ALICE_HOOK_MARKERS))
        for marker in install_hooks.RETIRED_HOOK_MARKERS:
            self.assertNotIn(marker, install_hooks.GHOST_ALICE_HOOK_MARKERS)

    def test_install_report_lists_the_installed_core_hooks(self):
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                runners = set(re.findall(r"\[hook-runner:([a-z0-9-]+)\]",
                                         " ".join(_commands(self._read_settings(platform)))))
                self.assertEqual(runners, set(hook_definitions.CORE_HOOK_IDS))
        self.assertEqual(report.hook_suite_label(), ", ".join(hook_definitions.CORE_HOOK_IDS))
        self.assertEqual(hosts.HOOK_ACTION_LABEL, " + ".join(hook_definitions.CORE_HOOK_IDS))


if __name__ == "__main__":
    unittest.main()

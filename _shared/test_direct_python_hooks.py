#!/usr/bin/env python3
"""Exercise isolated Python hooks, runtime selection, trust and migration of legacy hook commands."""

from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SHARED_DIR = Path(__file__).resolve().parent
REPO_ROOT = SHARED_DIR.parent
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

import codex_config_toml as tomllib
import hook_definitions
import hook_profile_gate
import install_destination
import install_doctor
import install_hooks
import runtime_config
import runtime_resolver
from installer_testing import destination_fixture, installer_env
from test_addon_hooks import _make_addon


def _make_executable(path: Path) -> None:
    if os.name != "nt":
        path.chmod(path.stat().st_mode | 0o700)


def _all_hook_commands(settings: dict) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for event, groups in settings.get("hooks", {}).items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            for hook in group.get("hooks", []):
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    rows.append((event, hook["command"]))
    return rows


def _legacy_shell_v1_runner_command(
    hook_id: str,
    inner_command: str,
    marker: str,
    *,
    platform: str,
    script: Path,
    binding_b64: str,
    install_python: str = "/usr/bin/python3",
) -> str:
    quoted_py = "'" + install_python.replace("'", "'\"'\"'") + "'"
    launcher = hook_definitions.POSIX_HOOK_PYTHON_LAUNCHER.replace(
        "__GHOST_ALICE_INSTALL_PYTHON__", quoted_py
    )
    runner_args = hook_definitions.encode_hook_runner_args(
        hook_id, inner_command, platform, binding_b64
    )
    visible_hint = " ghost-alice-hook.mjs" if "ghost-alice-hook.mjs" in inner_command else ""
    parts = [
        "/bin/sh",
        "-c",
        launcher,
        "ghost-alice-python",
        script.as_posix(),
        *runner_args,
    ]
    return (
        f"{shlex.join(parts)} # {marker} "
        f"[hook-runner:{hook_definitions.normalize_hook_id(hook_id)}]{visible_hint}"
    )


def _legacy_direct_v1_runner_command(
    hook_id: str,
    inner_command: str,
    marker: str,
    *,
    platform: str,
    script: Path,
    binding_b64: str,
    install_python: str | None = None,
) -> str:
    python_exe = install_python or sys.executable
    runner_args = hook_definitions.encode_hook_runner_args(
        hook_id, inner_command, platform, binding_b64
    )
    visible_hint = " ghost-alice-hook.mjs" if "ghost-alice-hook.mjs" in inner_command else ""
    parts = [python_exe, script.as_posix(), *runner_args]
    return (
        f"{shlex.join(parts)} # {marker} "
        f"[hook-runner:{hook_definitions.normalize_hook_id(hook_id)}]{visible_hint}"
    )


class ZeroRegexStaticTest(unittest.TestCase):
    """Keep hook installation and diagnostics independent of regular expressions."""

    def test_install_hooks_and_install_doctor_have_no_re_import(self) -> None:
        for filename in ("hook_definitions.py", "install_hooks.py", "install_doctor.py"):
            with self.subTest(file=filename):
                source = (SHARED_DIR / filename).read_text(encoding="utf-8")
                tree = ast.parse(source)
                imported_re: list[int] = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == "re" or alias.name.startswith("re."):
                                imported_re.append(node.lineno)
                    elif isinstance(node, ast.ImportFrom):
                        if node.module == "re" or (node.module and node.module.startswith("re.")):
                            imported_re.append(node.lineno)
                self.assertEqual(imported_re, [], f"{filename} still imports re at lines {imported_re}")

    def test_import_install_hooks_spawns_no_subprocess(self) -> None:
        script = (
            "import subprocess, sys\n"
            f"sys.path.insert(0, {str(SHARED_DIR)!r})\n"
            "def _fail(*args, **kwargs):\n"
            "    raise AssertionError(f'unexpected subprocess at import: {args!r}')\n"
            "subprocess.run = _fail\n"
            "subprocess.Popen = _fail\n"
            "import install_hooks\n"
            "assert 'claude' in install_hooks.PLATFORMS\n"
            "print('IMPORT_CLEAN')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "IMPORT_CLEAN")


class IsolatedHookCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = installer_env(self.root)
        env[install_hooks.HOOK_SHARED_DIR_ENV] = str(SHARED_DIR)
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))

    def _create_platform_dir(self, platform: str) -> Path:
        directory = self.root / f".{platform}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _settings_path(self, platform: str) -> Path:
        return install_hooks.PLATFORMS[platform]["hook_file"]()

    def _read_settings(self, platform: str) -> dict:
        return json.loads(self._settings_path(platform).read_text(encoding="utf-8"))

    def _fake_node(self, name: str = "node", *, subdir: str = "fake-node") -> Path:
        node = self.root / subdir / name
        node.parent.mkdir(parents=True, exist_ok=True)
        node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        _make_executable(node)
        return node


class DirectPythonGenerationTest(IsolatedHookCase):
    """Run both native hook formats with isolated Python and literal arguments."""

    def test_claude_and_codex_generate_direct_isolated_python_v2_without_shell_wrapper(self) -> None:
        addon_src = _make_addon(self.root / "addon-src", [
            {"id": "obs", "event": "post_tool_use", "script": "hooks/obs.py"},
        ])
        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                status = install_hooks.install_hook(platform, addon_sources=[str(addon_src)])
                self.assertEqual(status.legacy_status, "installed")
                settings = self._read_settings(platform)
                rows = _all_hook_commands(settings)
                self.assertGreaterEqual(len(rows), 7)
                seen_ids: set[str] = set()
                for event, cmd in rows:
                    self.assertNotIn("/bin/sh -c", cmd, f"{platform}:{event} emitted /bin/sh -c")
                    self.assertNotIn("for py in", cmd, f"{platform}:{event} emitted POSIX search loop")
                    self.assertNotIn("ghost-alice-python", cmd)
                    parsed = hook_definitions.parse_hook_runner_command(cmd)
                    self.assertIsNotNone(parsed, f"Failed to parse {cmd}")
                    assert parsed is not None
                    self.assertEqual(parsed["format"], hook_definitions.RUNNER_FORMAT_DIRECT_ISOLATED_V2)
                    self.assertEqual(parsed["payload_version"], "v2")
                    self.assertIsNotNone(parsed["binding"])
                    structured = hook_definitions.parse_structured_hook_payload(parsed["command"])
                    self.assertIsNotNone(structured, f"Expected v2 structured payload in {cmd}")
                    assert structured is not None
                    seen_ids.add(parsed["hook_id"])
                    if parsed["hook_id"] == "session-start":
                        self.assertIs(structured["non_blocking"], True)
                        self.assertNotIn("|| true", cmd)
                        self.assertNotIn("|| true", parsed["command"])
                    elif parsed["hook_id"] == "tool-checkpoint":
                        self.assertEqual(structured["runtime"], "node")
                        self.assertTrue(structured["script_path"].endswith("ghost-alice-hook.mjs"))
                        self.assertEqual(structured["arguments"], ["--platform", platform, "--event", "PreToolUse"])
                        self.assertIs(structured["non_blocking"], False)
                    else:
                        self.assertEqual(structured["runtime"], "python")
                        self.assertIs(structured["non_blocking"], False)
                self.assertTrue(set(hook_definitions.CORE_HOOK_IDS).issubset(seen_ids))
                self.assertIn("obs", seen_ids)

    @unittest.skipIf(os.name == "nt", "POSIX GUI narrow PATH test")
    def test_narrow_gui_path_executes_installed_direct_python_hooks(self) -> None:
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        settings = self._read_settings("codex")
        empty_cwd = self.root / "empty-cwd"
        empty_cwd.mkdir()
        narrow_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "USERPROFILE": str(self.root),
        }
        tested = 0
        for event, cmd in _all_hook_commands(settings):
            parsed = hook_definitions.parse_hook_runner_command(cmd)
            assert parsed is not None
            if parsed["hook_id"] == "tool-checkpoint":
                continue  # PreToolUse requires Node, tested separately
            payload_in = json.dumps({
                "hook_event_name": event,
                "session_id": "px03-narrow-path",
                "tool_name": "Read",
                "tool_input": {"path": "README.md"},
                "last_assistant_message": "Simple answer.",
            })
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=empty_cwd,
                env=narrow_env,
                input=payload_in,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{parsed['hook_id']} failed: {proc.stderr}")
            if parsed["hook_id"] in {"session-intent", "session-start", "session-receipt", "completion"}:
                data = json.loads(proc.stdout)
                self.assertTrue(data.get("continue"), f"{parsed['hook_id']} stdout: {proc.stdout}")
            tested += 1
        self.assertEqual(tested, 5)

    @unittest.skipIf(os.name == "nt", "POSIX literal path quoting test")
    def test_literal_path_quoting_with_spaces_korean_quotes_and_metacharacters(self) -> None:
        tricky_dir = self.root / "한글 경로 'quote' $HOME `touch pwned`"
        tricky_dir.mkdir()
        script = tricky_dir / "probe.py"
        script.write_text(
            "import json, sys\nprint(json.dumps([__file__, sys.argv[1:], bool(sys.flags.isolated), bool(sys.flags.utf8_mode)]))\n",
            encoding="utf-8",
        )
        arg = str(tricky_dir / "arg with 'quotes' & $VARS.json")
        cmd = install_hooks._hook_python_invocation(script, arg, comment="[test] literal")
        self.assertNotIn("/bin/sh -c", cmd)
        proc = subprocess.run(
            ["/bin/sh", "-c", cmd],
            cwd=self.root,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        actual_file, actual_args, isolated, utf8_mode = json.loads(proc.stdout)
        self.assertEqual(Path(actual_file).resolve(), script.resolve())
        self.assertEqual(actual_args, [arg])
        self.assertTrue(isolated)
        self.assertTrue(utf8_mode)
        self.assertFalse((self.root / "pwned").exists())


class StructuredPayloadNonBlockingTest(IsolatedHookCase):
    """Preserve the non-blocking behavior of legacy hooks with structured payloads."""

    def test_structured_v2_non_blocking_matches_legacy_or_true_parity(self) -> None:
        failing_script = self.root / "fail_hook.py"
        failing_script.write_text(
            "import json, sys\nprint(json.dumps({'continue': True, 'note': 'partial'}))\nsys.exit(3)\n",
            encoding="utf-8",
        )
        gate_script = SHARED_DIR / "hook_profile_gate.py"
        destination = install_destination.InstallDestination(
            mode="normal",
            owned_root=str(self.root),
            platform_dir=str(self.root / ".codex"),
            skills_dir=str(self.root / ".agents/skills"),
            ghost_root=str(self.root / ".ghost-alice"),
            ledger_root=str(self.root / ".ghost-alice/session-intent"),
            project_root=str(REPO_ROOT),
            core_source_root=str(REPO_ROOT),
            runtime_shared_dir=str(SHARED_DIR),
        )
        binding_b64 = install_destination.encode_binding(destination.binding())
        v2_non_blocking = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_id="session-start",
            script_path=failing_script.as_posix(),
            arguments=(),
            non_blocking=True,
        )
        v2_blocking = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_id="session-start",
            script_path=failing_script.as_posix(),
            arguments=(),
            non_blocking=False,
        )
        v1_or_true = f"__GHOST_ALICE_HOOK_PYTHON__ {shlex.quote(failing_script.as_posix())} || true"

        def run_payload(payload_text: str) -> subprocess.CompletedProcess:
            args = hook_definitions.encode_hook_runner_args("session-start", payload_text, "codex", binding_b64)
            return subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(gate_script), *args],
                cwd=self.root,
                env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
                input="{}",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        res_v2_nb = run_payload(v2_non_blocking)
        res_v1_nb = run_payload(v1_or_true)
        res_v2_blk = run_payload(v2_blocking)

        self.assertEqual(res_v2_nb.returncode, 0, res_v2_nb.stderr)
        self.assertEqual(res_v1_nb.returncode, 0, res_v1_nb.stderr)
        self.assertEqual(res_v2_blk.returncode, 3)


class HookOwnershipAndPreservationTest(IsolatedHookCase):
    """Keep user hooks and trust decisions intact when updating managed hooks."""

    def test_classify_hook_ownership_four_tiers(self) -> None:
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        settings = self._read_settings("codex")
        verified_cmd = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        self.assertEqual(
            install_hooks.classify_hook_ownership(verified_cmd, event="UserPromptSubmit"),
            "verified_owned",
        )

        # Legacy shell v1 and legacy direct python v1 -> recognized_legacy
        dest = install_hooks._default_destination("codex")
        binding_b64 = install_destination.encode_binding(dest.binding())
        legacy_shell = _legacy_shell_v1_runner_command(
            "session-intent",
            f"__GHOST_ALICE_HOOK_PYTHON__ {SHARED_DIR / 'session_intent_analyzer_hook.py'}",
            install_hooks.SESSION_INTENT_MARKER,
            platform="codex",
            script=SHARED_DIR / "hook_profile_gate.py",
            binding_b64=binding_b64,
        )
        legacy_direct = _legacy_direct_v1_runner_command(
            "session-intent",
            f"__GHOST_ALICE_HOOK_PYTHON__ {SHARED_DIR / 'session_intent_analyzer_hook.py'}",
            install_hooks.SESSION_INTENT_MARKER,
            platform="codex",
            script=SHARED_DIR / "hook_profile_gate.py",
            binding_b64=binding_b64,
        )
        self.assertEqual(
            install_hooks.classify_hook_ownership(legacy_shell, event="UserPromptSubmit"),
            "recognized_legacy",
        )
        self.assertEqual(
            install_hooks.classify_hook_ownership(legacy_direct, event="UserPromptSubmit"),
            "recognized_legacy",
        )

        # Candidate: marker substrings or fake comments without runner proof
        candidates = (
            ('/Users/user/.iterm2/cc-status --note "[session-intent-analyzer]"', "UserPromptSubmit"),
            ("echo user # [addon:watcher] watch [hook-runner:watch]", "PostToolUse"),
            ("echo unrelated # [completion-reminder] AGENTS.md", "PostToolUse"),
            ("my-wrapper hook_profile_gate.py --custom", "UserPromptSubmit"),
        )
        for cmd, ev in candidates:
            with self.subTest(cmd=cmd, event=ev):
                self.assertEqual(install_hooks.classify_hook_ownership(cmd, event=ev), "candidate")

        # Unowned: completely unrelated user hooks
        for cmd in ("/Users/user/.iterm2/cc-status", "echo hello", ""):
            with self.subTest(cmd=cmd):
                self.assertEqual(install_hooks.classify_hook_ownership(cmd, event="Stop"), "unowned")

    def test_preserves_iterm2_cc_status_and_candidate_substrings_and_codex_trust(self) -> None:
        # Claude: 10 iterm2/cc-status hooks across events including StopFailure + candidate substring hook
        self._create_platform_dir("claude")
        iterm_events = (
            "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
            "PostToolUseFailure", "Stop", "StopFailure", "Notification",
            "SubagentStart", "SubagentStop",
        )
        claude_hooks = {
            ev: [{"matcher": "", "hooks": [{"type": "command", "command": f"/Users/u/.iterm2/cc-status {ev}"}]}]
            for ev in iterm_events
        }
        candidate_cmd = '/Users/u/.iterm2/cc-status --label "[session-intent-analyzer]"'
        claude_hooks["UserPromptSubmit"].append({
            "matcher": "",
            "hooks": [{"type": "command", "command": candidate_cmd}],
        })
        self._settings_path("claude").write_text(json.dumps({"hooks": claude_hooks}), encoding="utf-8")

        self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")
        self.assertEqual(install_hooks.check_status("claude"), "installed")
        after_install = self._read_settings("claude")
        for ev in iterm_events:
            cmds = [h["command"] for g in after_install["hooks"].get(ev, []) for h in g["hooks"]]
            self.assertIn(f"/Users/u/.iterm2/cc-status {ev}", cmds)
        prompt_cmds = [h["command"] for g in after_install["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertIn(candidate_cmd, prompt_cmds)

        # Uninstall removes ONLY owned hooks, leaving all 10 iterm2 + candidate untouched
        self.assertEqual(install_hooks.uninstall_hook("claude").legacy_status, "removed")
        after_uninstall = self._read_settings("claude")
        for ev in iterm_events:
            cmds = [h["command"] for g in after_uninstall["hooks"].get(ev, []) for h in g["hooks"]]
            self.assertIn(f"/Users/u/.iterm2/cc-status {ev}", cmds)
        prompt_cmds = [h["command"] for g in after_uninstall["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertIn(candidate_cmd, prompt_cmds)

        # Codex: never trusts candidate or unowned hooks
        self._create_platform_dir("codex")
        self._settings_path("codex").write_text(json.dumps({
            "hooks": {
                "UserPromptSubmit": [{"matcher": "", "hooks": [
                    {"type": "command", "command": candidate_cmd},
                    {"type": "command", "command": "/Users/u/.iterm2/cc-status"},
                ]}]
            }
        }), encoding="utf-8")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        codex_settings = self._read_settings("codex")
        codex_toml = tomllib.loads((self.root / ".codex" / "config.toml").read_text(encoding="utf-8"))
        state = codex_toml.get("hooks", {}).get("state", {})
        hooks_file = self._settings_path("codex")
        # Candidate is index 0, iterm2 is index 1 -> neither may be trusted!
        self.assertNotIn(f"{hooks_file}:user_prompt_submit:0:0", state)
        self.assertNotIn(f"{hooks_file}:user_prompt_submit:0:1", state)
        # Candidate and unowned commands preserved intact
        codex_prompt_cmds = [h["command"] for g in codex_settings["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertIn(candidate_cmd, codex_prompt_cmds)
        self.assertIn("/Users/u/.iterm2/cc-status", codex_prompt_cmds)

    def test_codex_install_rolls_back_config_toml_atomically_on_settings_failure(self) -> None:
        self._create_platform_dir("codex")
        config_toml = self.root / ".codex" / "config.toml"
        original_toml = b'[features]\nmulti_agent = true\n'
        config_toml.write_bytes(original_toml)

        with mock.patch.object(install_hooks, "_write_settings", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                install_hooks.install_hook("codex")

        self.assertEqual(config_toml.read_bytes(), original_toml)
        self.assertFalse(self._settings_path("codex").exists())


class LegacyHookMigrationTest(IsolatedHookCase):
    """Migrate hooks from 0.8.0 through 0.8.2 and deduplicate mixed formats."""

    def _build_legacy_suite(self, platform: str, *, format_kind: str, dest: install_destination.InstallDestination) -> dict:
        binding_b64 = install_destination.encode_binding(dest.binding())
        script = Path(dest.runtime_shared_dir) / "hook_profile_gate.py"
        maker = _legacy_shell_v1_runner_command if format_kind == "legacy_shell_v1" else _legacy_direct_v1_runner_command
        with install_destination.use(dest):
            intent_inner = install_hooks._session_intent_analyzer_command(
                platform=platform, output_format="json", payload_mode=True
            ) + f" # {install_hooks.SESSION_INTENT_MARKER}"
            start_inner = install_hooks._session_start_command(
                platform=platform, output_format="json", payload_mode=True
            )
            receipt_inner = install_hooks._session_intent_analyzer_command(
                platform=platform, output_format="json", payload_mode=True, context="session_start"
            ) + f" # {install_hooks.SESSION_RECEIPT_MARKER}"
            stop_inner = install_hooks._stop_hook_command(platform, payload_mode=True)
            io_inner = install_hooks._io_trace_hook_command(payload_mode=True)
            tool_inner = install_hooks._dispatcher_hook_command(platform, "PreToolUse")

        hooks: dict = {
            "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "command", "command": maker(
                "session-intent", intent_inner, install_hooks.SESSION_INTENT_MARKER,
                platform=platform, script=script, binding_b64=binding_b64,
            )}]}],
            "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": maker(
                "tool-checkpoint", tool_inner, install_hooks.TOOL_CHECKPOINT_MARKER,
                platform=platform, script=script, binding_b64=binding_b64,
            )}]}],
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": maker(
                "completion", stop_inner, install_hooks.STOP_HOOK_MARKER,
                platform=platform, script=script, binding_b64=binding_b64,
            )}]}],
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": maker(
                    "session-start", start_inner, install_hooks.SESSION_START_MARKER,
                    platform=platform, script=script, binding_b64=binding_b64,
                )}]},
                {"matcher": "", "hooks": [{"type": "command", "command": maker(
                    "session-receipt", receipt_inner, install_hooks.SESSION_RECEIPT_MARKER,
                    platform=platform, script=script, binding_b64=binding_b64,
                )}]},
            ],
            "PostToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": maker(
                "io-trace", io_inner, install_hooks.IO_TRACE_MARKER,
                platform=platform, script=script, binding_b64=binding_b64,
            )}]}],
        }
        if platform == "claude":
            hooks["PostToolUseFailure"] = [{"matcher": "", "hooks": [{"type": "command", "command": maker(
                "io-trace", io_inner, install_hooks.IO_TRACE_MARKER,
                platform=platform, script=script, binding_b64=binding_b64,
            )}]}]
        return {"hooks": hooks}

    def test_080_081_082_fixtures_retarget_upgrade_and_uninstall(self) -> None:
        for release_label, format_kind, platform in (
            ("0.8.0-win-direct", "legacy_direct_python_v1", "claude"),
            ("0.8.1-posix-shell", "legacy_shell_v1", "codex"),
            ("0.8.2-posix-shell", "legacy_shell_v1", "claude"),
        ):
            with self.subTest(release=release_label, platform=platform):
                sub_root = self.root / release_label
                sub_root.mkdir()
                plat_dir = sub_root / f".{platform}"
                plat_dir.mkdir()
                old_ledger = sub_root / "ledger-old"
                new_ledger = sub_root / "ledger-new"
                dest = install_destination.InstallDestination(
                    mode="normal",
                    owned_root=str(sub_root),
                    platform_dir=str(plat_dir),
                    skills_dir=str(sub_root / "skills"),
                    ghost_root=str(sub_root / ".ghost-alice"),
                    ledger_root=str(old_ledger),
                    project_root=str(REPO_ROOT),
                    core_source_root=str(REPO_ROOT),
                    runtime_shared_dir=str(SHARED_DIR),
                )
                settings_file = plat_dir / ("hooks.json" if platform == "codex" else "settings.json")
                settings_file.write_text(
                    json.dumps(self._build_legacy_suite(platform, format_kind=format_kind, dest=dest)),
                    encoding="utf-8",
                )
                if platform == "codex":
                    (plat_dir / "config.toml").write_text("[features]\nhooks = true\n", encoding="utf-8")

                with install_destination.use(dest):
                    # 1. Ledger root discovery works on legacy fixtures
                    self.assertEqual(install_hooks.installed_hook_ledger_roots(platform), {str(old_ledger)})
                    # 2. prepare_ledger_retarget preserves legacy format while updating ledger root!
                    prepared = install_hooks.prepare_ledger_retarget(platform, destination=dest, ledger_root=new_ledger)
                    self.assertIn(settings_file, prepared)
                    retargeted = json.loads(prepared[settings_file].decode("utf-8"))
                    for _, cmd in _all_hook_commands(retargeted):
                        parsed = hook_definitions.parse_hook_runner_command(cmd)
                        assert parsed is not None
                        self.assertEqual(parsed["format"], format_kind)
                        bound = install_destination.decode_binding(parsed["binding"])["destination"]
                        self.assertEqual(Path(bound["ledger_root"]).resolve(), new_ledger.resolve())
                    # 3. Upgrade migrates legacy fixture cleanly to direct_python_isolated_v2!
                    self.assertEqual(install_hooks.install_hook(platform, destination=dest).legacy_status, "installed")
                    upgraded = json.loads(settings_file.read_text(encoding="utf-8"))
                    for _, cmd in _all_hook_commands(upgraded):
                        parsed = hook_definitions.parse_hook_runner_command(cmd)
                        assert parsed is not None
                        self.assertEqual(parsed["format"], hook_definitions.RUNNER_FORMAT_DIRECT_ISOLATED_V2)
                        self.assertEqual(parsed["payload_version"], "v2")
                    # 4. prepare_ledger_retarget also works on upgraded v2 hooks!
                    prepared_v2 = install_hooks.prepare_ledger_retarget(platform, destination=dest, ledger_root=new_ledger)
                    self.assertIn(settings_file, prepared_v2)
                    # 5. Uninstall cleanly detaches everything
                    self.assertEqual(install_hooks.uninstall_hook(platform, destination=dest).legacy_status, "removed")
                    self.assertEqual(_all_hook_commands(json.loads(settings_file.read_text(encoding="utf-8"))), [])

    def test_mixed_legacy_and_v2_hooks_deduplicated_without_trust_misattribution(self) -> None:
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        dest = install_hooks._default_destination("codex")
        binding_b64 = install_destination.encode_binding(dest.binding())
        legacy_stop = _legacy_shell_v1_runner_command(
            "completion",
            install_hooks._stop_hook_command("codex", payload_mode=True),
            install_hooks.STOP_HOOK_MARKER,
            platform="codex",
            script=Path(dest.runtime_shared_dir) / "hook_profile_gate.py",
            binding_b64=binding_b64,
        )
        settings = self._read_settings("codex")
        user_stop = {"matcher": "", "hooks": [{"type": "command", "command": "echo keep-user-stop"}]}
        settings["hooks"]["Stop"].insert(0, {"matcher": "", "hooks": [{"type": "command", "command": legacy_stop}]})
        settings["hooks"]["Stop"].append(user_stop)
        self._settings_path("codex").write_text(json.dumps(settings), encoding="utf-8")

        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        after = self._read_settings("codex")
        stop_cmds = [h["command"] for g in after["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(len(stop_cmds), 2)
        self.assertIn("echo keep-user-stop", stop_cmds)
        managed_stops = [c for c in stop_cmds if install_hooks.classify_hook_ownership(c, event="Stop") == "verified_owned"]
        self.assertEqual(len(managed_stops), 1)


class HostRuntimeIsolationTest(IsolatedHookCase):
    """Resolve Claude and Codex runtimes independently."""

    def test_no_implicit_codex_or_claude_fallback(self) -> None:
        for invalid in ("", "unknown", "antigravity", "aside", None):
            with self.subTest(platform=invalid):
                with self.assertRaises(ValueError):
                    install_hooks._default_destination(invalid)  # type: ignore[arg-type]
        with mock.patch.dict(os.environ, {"GHOST_ALICE_SESSION_INTENT_ROOT": "", "GHOST_ALICE_PLATFORM": ""}):
            with self.assertRaises(ValueError):
                install_hooks._session_intent_root()
            with self.assertRaises(ValueError):
                install_hooks._hook_runner_command("completion", "echo x", install_hooks.STOP_HOOK_MARKER, platform_key=None)

    def test_claude_never_reads_codex_node_config_or_repl_env(self) -> None:
        codex_node = self._fake_node("node", subdir="codex-only-node")
        codex_toml = self.root / ".codex" / "config.toml"
        codex_toml.parent.mkdir(parents=True, exist_ok=True)
        codex_toml.write_text(
            "[mcp_servers.node_repl.env]\n"
            f"NODE_REPL_NODE_PATH = {json.dumps(codex_node.as_posix())}\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(install_hooks.shutil, "which", return_value=None),
            mock.patch.dict(
                os.environ,
                {"GHOST_ALICE_NODE": "", "NODE_REPL_NODE_PATH": str(codex_node)},
                clear=False,
            ),
        ):
            self.assertEqual(Path(install_hooks._resolve_node_runtime("codex")).resolve(), codex_node.resolve())
            self.assertIsNone(install_hooks._resolve_node_runtime("claude"))

            claude_diag = install_doctor._node_runtime_diagnostic(
                strict=True,
                codex_config=codex_toml,
                platform="claude",
                ghost_alice_root=self.root / ".ghost-alice",
            )
            self.assertEqual(claude_diag["status"], install_doctor.STATUS_ERROR)
            self.assertEqual(claude_diag["selection_source"], "unavailable")

            codex_diag = install_doctor._node_runtime_diagnostic(
                strict=True,
                codex_config=codex_toml,
                platform="codex",
                ghost_alice_root=self.root / ".ghost-alice",
            )
            self.assertEqual(codex_diag["status"], install_doctor.STATUS_OK)

    def test_ephemeral_versioned_node_path_is_not_pinned_in_config(self) -> None:
        ephemeral = self.root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__abc" / "node.exe"
        ephemeral.parent.mkdir(parents=True, exist_ok=True)
        ephemeral.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        _make_executable(ephemeral)
        self.assertTrue(runtime_resolver.is_ephemeral_versioned_path(ephemeral))
        persisted = install_hooks._persist_node_runtime("codex", ephemeral)
        self.assertFalse(persisted)
        cfg = runtime_config.load_config(home=self.root)
        self.assertNotIn("codex", cfg.get("hook_runtime", {}).get("node", {}))


class RuntimeAndHookDiagnosticsTest(IsolatedHookCase):
    """Diagnose runtime drift and report each stage of hook readiness."""

    def test_doctor_detects_homebrew_symlink_target_change_and_reverifies(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX symlink test")
        target_a = self.root / "cellar-a" / "python3"
        target_b = self.root / "cellar-b" / "python3"
        for target, body in ((target_a, "v1"), (target_b, "v2")):
            target.parent.mkdir(parents=True)
            target.write_text(f"#!/bin/sh\n# {body}\nexec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8")
            _make_executable(target)
        link = self.root / "bin" / "python3"
        link.parent.mkdir(parents=True)
        link.symlink_to(target_a)

        ghost_root = self.root / ".ghost-alice"
        ghost_root.mkdir(parents=True, exist_ok=True)
        initial = runtime_resolver.resolve_python_runtime(consumer="hooks", explicit_path=link)
        (ghost_root / "config.json").write_text(
            json.dumps({
                "hook_runtime": {
                    "python": {
                        "hooks": {
                            "launch_path": str(link),
                            "resolved_path": initial.resolved_path,
                            "executable_identity": initial.executable_identity,
                        }
                    }
                }
            }),
            encoding="utf-8",
        )
        # Swap symlink to target_b (still valid 3.11+!)
        link.unlink()
        link.symlink_to(target_b)

        diag = install_doctor._python_runtime_diagnostic(
            consumer="hooks",
            ghost_alice_root=ghost_root,
            strict=True,
        )
        self.assertTrue(diag["symlink_target_changed"])
        self.assertEqual(diag["reason"], "symlink_target_changed")
        self.assertEqual(diag["status"], install_doctor.STATUS_WARNING)
        self.assertEqual(Path(diag["resolved_path"]).resolve(), target_b.resolve())

    def test_doctor_reports_missing_downgraded_and_explicit_missing_python(self) -> None:
        ghost_root = self.root / ".ghost-alice"
        ghost_root.mkdir(parents=True, exist_ok=True)
        missing_py = self.root / "deleted" / "python3"
        (ghost_root / "config.json").write_text(
            json.dumps({"hook_runtime": {"python": {"hooks": str(missing_py)}}}),
            encoding="utf-8",
        )

        diag_missing = install_doctor._python_runtime_diagnostic(
            consumer="hooks",
            ghost_alice_root=ghost_root,
            strict=True,
        )
        self.assertTrue(diag_missing["registered_missing"])
        self.assertEqual(diag_missing["reason"], "python_missing")
        self.assertEqual(diag_missing["status"], install_doctor.STATUS_ERROR)
        self.assertTrue(diag_missing["fallback_available"])

        # Downgraded Python (< 3.11)
        old_py = self.root / "old-py" / "python3"
        old_py.parent.mkdir(parents=True)
        old_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        _make_executable(old_py)
        (ghost_root / "config.json").write_text(
            json.dumps({"hook_runtime": {"python": {"hooks": str(old_py)}}}),
            encoding="utf-8",
        )
        diag_downgraded = install_doctor._python_runtime_diagnostic(
            consumer="hooks",
            ghost_alice_root=ghost_root,
            strict=True,
            probe_fn=lambda exe, *, consumer="hooks": (False, (3, 10, 9), "version_too_old:3.10.9<3.11"),
        )
        self.assertEqual(diag_downgraded["reason"], "python_downgraded")
        self.assertEqual(diag_downgraded["status"], install_doctor.STATUS_ERROR)

        # Missing explicit user selection preserved distinctly
        explicit_missing = self.root / "user-explicit-missing" / "python3"
        diag_explicit = install_doctor._python_runtime_diagnostic(
            consumer="hooks",
            ghost_alice_root=ghost_root,
            env={"PATH": os.environ.get("PATH", ""), "GHOST_ALICE_PYTHON": str(explicit_missing)},
            strict=True,
        )
        self.assertEqual(diag_explicit["selection_source"], "explicit_user")
        self.assertEqual(diag_explicit["registered_status"], "missing")
        self.assertTrue(diag_explicit["registered_missing"])
        self.assertEqual(diag_explicit["status"], install_doctor.STATUS_ERROR)

    def test_doctor_node_diagnostic_reports_registered_missing_fallback_and_provider(self) -> None:
        ghost_root = self.root / ".ghost-alice"
        ghost_root.mkdir(parents=True, exist_ok=True)
        missing_appx = self.root / "WindowsApps" / "OpenAI.Codex_26.1218.5643.0_x64__abc" / "node.exe"
        (ghost_root / "config.json").write_text(
            json.dumps({"hook_runtime": {"node": {"codex": str(missing_appx)}}}),
            encoding="utf-8",
        )
        path_node = self._fake_node("node", subdir="path-bin")
        with mock.patch.object(install_doctor.shutil, "which", return_value=str(path_node)):
            diag = install_doctor._node_runtime_diagnostic(
                strict=False,
                platform="codex",
                ghost_alice_root=ghost_root,
            )
        self.assertEqual(diag["status"], install_doctor.STATUS_WARNING)
        self.assertTrue(diag["registered_missing"])
        self.assertTrue(diag["fallback_available"])
        self.assertTrue(bool(diag["selected_provider"]))

    def test_doctor_hook_config_audit_recognizes_v1_v2_and_ignores_candidate_substrings(self) -> None:
        runtime_shared = self.root / ".ghost-alice" / "runtime" / "current" / "_shared"
        runtime_shared.mkdir(parents=True)
        for name in ("hook_profile_gate.py", "session_intent_analyzer_hook.py", "io_trace_hook.py"):
            (runtime_shared / name).write_text("# fixture\n", encoding="utf-8")
        dest = install_destination.InstallDestination(
            mode="normal",
            owned_root=str(self.root),
            platform_dir=str(self.root / ".claude"),
            skills_dir=str(self.root / ".claude/skills"),
            ghost_root=str(self.root / ".ghost-alice"),
            ledger_root=str(self.root / ".ghost-alice/session-intent"),
            project_root=str(REPO_ROOT),
            core_source_root=str(REPO_ROOT),
            runtime_shared_dir=str(runtime_shared),
        )
        binding_b64 = install_destination.encode_binding(dest.binding())
        with install_destination.use(dest):
            v2_cmd = install_hooks._entry_command(
                install_hooks._platform_session_intent_entry("claude", "UserPromptSubmit")
            )
        v1_shell = _legacy_shell_v1_runner_command(
            "io-trace",
            f'__GHOST_ALICE_HOOK_PYTHON__ "{(runtime_shared / "io_trace_hook.py").as_posix()}"',
            install_hooks.IO_TRACE_MARKER,
            platform="claude",
            script=runtime_shared / "hook_profile_gate.py",
            binding_b64=binding_b64,
        )
        candidate_non_owned = '/Users/u/.iterm2/cc-status --note "[session-intent-analyzer]"'

        findings = install_doctor._runtime_hook_config_audit([v2_cmd, v1_shell, candidate_non_owned], runtime_shared)
        self.assertEqual(len(findings), 2)
        self.assertEqual([f["reason"] for f in findings], ["runtime-core-referenced", "runtime-core-referenced"])

    def test_doctor_exposes_five_independent_states_and_json_format(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        ghost = self.root / ".ghost-alice"
        snapshot = ghost / "pending-merges" / "claude" / "snapshot.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("{}", encoding="utf-8")
        node = self._fake_node("node", subdir="node-bin")

        args = install_doctor._parse_args([
            "--platform", "claude",
            "--repo-root", str(repo),
            "--encoding-root", str(repo),
            "--ghost-alice-root", str(ghost),
            "--format", "json",
        ])
        out = io.StringIO()
        with (
            mock.patch.object(install_doctor.shutil, "which", return_value=str(node)),
            contextlib.redirect_stdout(out),
        ):
            rc = install_doctor.run(args)
        self.assertEqual(rc, 0, out.getvalue())
        report = json.loads(out.getvalue())
        self.assertIn("states", report)
        states = report["states"]
        self.assertEqual(
            set(states.keys()),
            {"installed", "configured", "runtime_started", "host_adopted", "recording_verified"},
        )
        self.assertEqual(states["host_adopted"], "unknown")
        self.assertEqual(states["recording_verified"], "unknown")
        self.assertIn("python_runtime", report)
        self.assertIn("node_runtime", report)

    def test_install_hook_persists_python_runtime_in_config_json(self) -> None:
        self._create_platform_dir("claude")
        node = self._fake_node("node", subdir="node-bin")
        with mock.patch.object(install_hooks.shutil, "which", return_value=str(node)):
            install_hooks.install_hook("claude", addon_sources=[])
        cfg = runtime_config.load_config(home=self.root)
        py_entry = cfg.get("hook_runtime", {}).get("python", {}).get("hooks")
        self.assertIsInstance(py_entry, dict, cfg)
        self.assertTrue(Path(py_entry["launch_path"]).is_absolute())
        self.assertTrue(Path(py_entry["resolved_path"]).is_absolute())
        self.assertIn("executable_identity", py_entry)

    def test_doctor_node_preserves_missing_registered_and_resolver_explicit_choice(self) -> None:
        ghost_root = self.root / ".ghost-alice"
        ghost_root.mkdir(parents=True, exist_ok=True)
        path_node = self._fake_node("node.exe" if os.name == "nt" else "node", subdir="path-bin")
        missing_explicit = self.root / "missing-explicit" / "node"
        resolved = runtime_resolver.resolve_node_runtime(
            platform="claude",
            explicit_path=missing_explicit,
            env={"PATH": str(path_node.parent)},
        )
        self.assertEqual(resolved.selection_source, "explicit_user")
        self.assertEqual(resolved.registered_status, "missing")
        self.assertTrue(resolved.registered_missing)
        self.assertTrue(resolved.fallback_available)


class HookOwnershipScopeTest(IsolatedHookCase):
    """Limit hook edits to the selected installation and platform."""

    def test_user_scripts_and_lookalike_reminders_survive_install_and_removal(self) -> None:
        commands = [
            "python3 /work/tools/_shared/local_status.py # [session-intent-analyzer]",
            "python3 /work/tools/session_intent_analyzer_hook.py # [session-intent-analyzer]",
            "echo 'Internal instruction: verify my status' # [session-intent-analyzer]",
            "python3 /work/.ghost-alice/runtime/my_tool.py # [session-intent-analyzer]",
            "echo 'Internal instruction: verify my status' # [web-search-first]",
            "python3 /old/_shared/io_trace_hook.py # [session-intent-analyzer]",
            "python3 /old/_shared/session_intent_analyzer_hook.py && echo keep # [session-intent-analyzer]",
            "python3 -c \"import sys,base64;sys.stdout.buffer.write(base64.b64decode('eA=='))\" # [session-intent-analyzer]",
        ]
        for platform in ("claude", "codex"):
            self._create_platform_dir(platform)
            settings = self._settings_path(platform)
            settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": cmd} for cmd in commands]}
            ]}}), encoding="utf-8")
            for cmd in commands:
                with self.subTest(cmd=cmd, platform=platform):
                    self.assertEqual(install_hooks.classify_hook_ownership(cmd, event="UserPromptSubmit"), "candidate")
            for action in (install_hooks.install_hook, install_hooks.uninstall_hook):
                with self.subTest(action=action.__name__, platform=platform):
                    action(platform)
                    actual = [cmd for _, cmd in _all_hook_commands(self._read_settings(platform))]
                    self.assertEqual([cmd for cmd in actual if cmd in commands], commands)

    def test_bound_v2_foreign_runner_or_foreign_payload_is_preserved(self) -> None:
        self._create_platform_dir("codex")
        managed = install_hooks._entry_command(install_hooks._platform_stop_hook_entry("codex", "Stop"))
        parsed = hook_definitions.parse_hook_runner_command(managed)
        wrong_runner = managed.replace("hook_profile_gate.py", "other/hook_profile_gate.py", 1)
        foreign_payload = hook_definitions.encode_structured_hook_payload(
            runtime="python", script_id="completion", script_path=(self.root / "my.py").as_posix(),
            arguments=("--platform", "codex"), non_blocking=False,
        )
        wrong_payload = hook_definitions.rewrite_hook_runner_command(
            managed, binding=parsed["binding"], payload=foreign_payload,
        )
        unexpected_args = hook_definitions.rewrite_hook_runner_command(
            managed, binding=parsed["binding"], payload=parsed["command"].replace('"codex"', '"claude"'),
        )
        unrecognized_inner = hook_definitions.rewrite_hook_runner_command(
            managed, binding=parsed["binding"], payload="python3 /work/tools/_shared/local_status.py",
        )
        commands = [wrong_runner, wrong_payload, unexpected_args, unrecognized_inner]
        self._settings_path("codex").write_text(json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": cmd} for cmd in commands]}
        ]}}), encoding="utf-8")
        install_hooks.install_hook("codex")
        install_hooks.uninstall_hook("codex")
        self.assertEqual([cmd for _, cmd in _all_hook_commands(self._read_settings("codex"))], commands)

    def test_standalone_generated_hook_binds_actual_runner_directory(self) -> None:
        with mock.patch.dict(os.environ, {install_hooks.HOOK_SHARED_DIR_ENV: ""}):
            command = install_hooks._entry_command(install_hooks._platform_session_intent_entry("claude", "UserPromptSubmit"))
        parsed = hook_definitions.parse_hook_runner_command(command)
        dest = install_destination.decode_binding(parsed["binding"])["destination"]
        self.assertEqual(Path(dest["runtime_shared_dir"]), Path(parsed["script"]).parent)

    def test_codex_legacy_direct_stop_disabled_decision_follows_replacement(self) -> None:
        directory = self._create_platform_dir("codex")
        settings = self._settings_path("codex")
        command = "python3 /old/_shared/claude_stop_verification_hook.py # " + install_hooks.STOP_HOOK_MARKER
        settings.write_text(json.dumps({"hooks": {"Stop": [
            install_hooks._command_entry(command), install_hooks._command_entry("echo keep")
        ]}}), encoding="utf-8")
        key = install_hooks._codex_hook_state_key(settings, "Stop", 0, 0)
        config = directory / "config.toml"
        config.write_text(f"[hooks.state.{json.dumps(key)}]\nenabled = false\n", encoding="utf-8")
        install_hooks.install_hook("codex")
        groups = self._read_settings("codex")["hooks"]["Stop"]
        self.assertEqual(groups[0]["hooks"][0]["command"], "echo keep")
        self.assertIn("hook_profile_gate.py", groups[1]["hooks"][0]["command"])
        state = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]["state"]
        new_key = install_hooks._codex_hook_state_key(settings, "Stop", 1, 0)
        self.assertIs(state[new_key].get("enabled"), False)
        self.assertNotIn(key, state)

    def test_arbitrary_user_command_with_trailing_marker_comment_is_candidate_and_preserved(self) -> None:
        user_commands = (
            "/Users/demo/bin/local-status # [session-intent-analyzer] notes",
            "/Users/demo/bin/local-status # [session-intent-analyzer]",
            "/Users/demo/bin/local-status # [web-search-first] notes",
            "/Users/demo/bin/local-status # [completion-reminder] AGENTS.md",
            "echo my-status # [io-trace] audit",
        )
        for cmd in user_commands:
            with self.subTest(cmd=cmd):
                self.assertEqual(
                    install_hooks.classify_hook_ownership(cmd, event="UserPromptSubmit"),
                    "candidate",
                )
                self.assertEqual(install_hooks.classify_hook_ownership(cmd), "candidate")

        for platform in ("claude", "codex"):
            with self.subTest(platform=platform):
                self._create_platform_dir(platform)
                self._settings_path(platform).write_text(
                    json.dumps({
                        "hooks": {
                            "UserPromptSubmit": [{"matcher": "", "hooks": [
                                {"type": "command", "command": user_commands[0]},
                                {"type": "command", "command": user_commands[1]},
                                {"type": "command", "command": user_commands[2]},
                            ]}],
                            "Stop": [{"matcher": "", "hooks": [
                                {"type": "command", "command": user_commands[3]},
                            ]}],
                            "PostToolUse": [{"matcher": "", "hooks": [
                                {"type": "command", "command": user_commands[4]},
                            ]}],
                        }
                    }),
                    encoding="utf-8",
                )
                self.assertEqual(install_hooks.install_hook(platform).legacy_status, "installed")
                after_install = [cmd for _, cmd in _all_hook_commands(self._read_settings(platform))]
                for cmd in user_commands:
                    self.assertIn(cmd, after_install, f"{platform} install deleted user command: {cmd}")

                self.assertEqual(install_hooks.uninstall_hook(platform).legacy_status, "removed")
                after_uninstall = [cmd for _, cmd in _all_hook_commands(self._read_settings(platform))]
                for cmd in user_commands:
                    self.assertIn(cmd, after_uninstall, f"{platform} uninstall deleted user command: {cmd}")

    def test_foreign_codex_and_foreign_install_v2_hooks_survive_claude_update_and_uninstall(self) -> None:
        self._create_platform_dir("claude")
        foreign_root = self.root / "other-installation"
        foreign_codex_dest = install_destination.InstallDestination(
            mode="normal",
            owned_root=str(foreign_root),
            platform_dir=str(foreign_root / ".codex"),
            skills_dir=str(foreign_root / ".agents/skills"),
            ghost_root=str(foreign_root / ".ghost-alice"),
            ledger_root=str(foreign_root / ".ghost-alice/session-intent"),
            project_root=str(REPO_ROOT),
            core_source_root=str(REPO_ROOT),
            runtime_shared_dir=str(SHARED_DIR),
        )
        foreign_claude_dest = install_destination.InstallDestination(
            mode="normal",
            owned_root=str(foreign_root),
            platform_dir=str(foreign_root / ".claude"),
            skills_dir=str(foreign_root / ".claude/skills"),
            ghost_root=str(foreign_root / ".ghost-alice"),
            ledger_root=str(foreign_root / ".ghost-alice/session-intent"),
            project_root=str(REPO_ROOT),
            core_source_root=str(REPO_ROOT),
            runtime_shared_dir=str(SHARED_DIR),
        )
        with install_destination.use(foreign_codex_dest):
            foreign_codex_full = install_hooks._entry_command(
                install_hooks._platform_stop_hook_entry("codex", "Stop")
            )
        # Strip trailing comment to reproduce a markerless user hook
        foreign_codex_markerless = foreign_codex_full.split(" # ", 1)[0]
        with install_destination.use(foreign_claude_dest):
            foreign_claude_stop = install_hooks._entry_command(
                install_hooks._platform_stop_hook_entry("claude", "Stop")
            )

        current_ghost = self.root / ".ghost-alice"
        self.assertEqual(
            install_hooks.classify_hook_ownership(
                foreign_codex_markerless, event="Stop", platform="claude", ghost_root=current_ghost
            ),
            "candidate",
        )
        self.assertEqual(
            install_hooks.classify_hook_ownership(
                foreign_claude_stop, event="Stop", platform="claude", ghost_root=current_ghost
            ),
            "candidate",
        )
        self.assertFalse(
            install_hooks._hook_runner_id_match(
                foreign_codex_markerless, "completion", platform="claude", ghost_root=current_ghost
            )
        )
        self.assertFalse(
            install_hooks._hook_runner_id_match(
                foreign_claude_stop, "completion", platform="claude", ghost_root=current_ghost
            )
        )

        self._settings_path("claude").write_text(
            json.dumps({
                "hooks": {
                    "Stop": [{"matcher": "", "hooks": [
                        {"type": "command", "command": foreign_codex_markerless},
                        {"type": "command", "command": foreign_claude_stop},
                    ]}]
                }
            }),
            encoding="utf-8",
        )

        self.assertEqual(install_hooks.install_hook("claude").legacy_status, "installed")
        stop_after_install = [
            h["command"] for g in self._read_settings("claude")["hooks"]["Stop"] for h in g["hooks"]
        ]
        self.assertIn(foreign_codex_markerless, stop_after_install)
        self.assertIn(foreign_claude_stop, stop_after_install)

        self.assertEqual(install_hooks.uninstall_hook("claude").legacy_status, "removed")
        stop_after_uninstall = [
            h["command"] for g in self._read_settings("claude")["hooks"]["Stop"] for h in g["hooks"]
        ]
        self.assertEqual(stop_after_uninstall, [foreign_codex_markerless, foreign_claude_stop])


class CustomPythonRoundTripAndTrustTest(IsolatedHookCase):
    """Preserve custom Python paths and disabled Codex hooks across rebinding."""

    def test_custom_python_basename_parses_v2_and_rejects_shells(self) -> None:
        v2_payload = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_path=(SHARED_DIR / "claude_stop_verification_hook.py").as_posix(),
            arguments=("--platform", "codex"),
            script_id="completion",
            non_blocking=False,
        )
        dest = install_hooks._default_destination("codex")
        binding_b64 = install_destination.encode_binding(dest.binding())
        runner_args = hook_definitions.encode_hook_runner_args("completion", v2_payload, "codex", binding_b64)
        gate_script = (SHARED_DIR / "hook_profile_gate.py").as_posix()

        custom_argv = ["/opt/custom/override-python", "-I", "-B", "-X", "utf8", gate_script, *runner_args]
        parsed = hook_definitions.parse_hook_runner_argv(custom_argv)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], hook_definitions.RUNNER_FORMAT_DIRECT_ISOLATED_V2)
        self.assertEqual(parsed["interpreter"], "/opt/custom/override-python")
        self.assertEqual(parsed["hook_id"], "completion")
        self.assertEqual(parsed["platform"], "codex")
        self.assertEqual(parsed["payload_version"], "v2")

        cmd_str = shlex.join(custom_argv) + " # [completion-reminder] AGENTS.md [hook-runner:completion]"
        self.assertEqual(hook_definitions.parse_hook_runner_command(cmd_str), parsed)

        for shell_exe in (
            "/bin/sh",
            "/bin/bash",
            "/bin/zsh",
            r"C:\Windows\System32\cmd.exe",
            r"C:\Program Files\PowerShell\7\pwsh.exe",
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        ):
            with self.subTest(shell=shell_exe):
                bad_argv = [shell_exe, "-I", "-B", "-X", "utf8", gate_script, *runner_args]
                self.assertIsNone(hook_definitions.parse_hook_runner_argv(bad_argv))

    @unittest.skipIf(os.name == "nt", "POSIX custom Python wrapper script test")
    def test_codex_rebind_to_override_python_round_trips_and_preserves_enabled_false(self) -> None:
        self._create_platform_dir("codex")
        self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")

        hooks_file = self._settings_path("codex")
        config_toml = self.root / ".codex" / "config.toml"
        stop_key = install_hooks._codex_hook_state_key(hooks_file, "Stop", 0, 0)
        original_toml = config_toml.read_text(encoding="utf-8")
        stop_header = f"[hooks.state.{json.dumps(stop_key)}]"
        self.assertIn(stop_header, original_toml)
        config_toml.write_text(
            original_toml.replace(stop_header, f"{stop_header}\nenabled = false", 1),
            encoding="utf-8",
        )

        override_py = self.root / "custom-bin" / "override-python"
        override_py.parent.mkdir(parents=True)
        override_py.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        _make_executable(override_py)

        with mock.patch.dict(os.environ, {"GHOST_ALICE_PYTHON": str(override_py)}, clear=False):
            self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")

        rebound_settings = self._read_settings("codex")
        stop_group = rebound_settings["hooks"]["Stop"][0]
        stop_cmd = stop_group["hooks"][0]["command"]
        parsed = hook_definitions.parse_hook_runner_command(stop_cmd)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], hook_definitions.RUNNER_FORMAT_DIRECT_ISOLATED_V2)
        self.assertEqual(Path(parsed["interpreter"]).resolve(), override_py.resolve())

        state_after_override = tomllib.loads(config_toml.read_text(encoding="utf-8"))["hooks"]["state"]
        expected_hash = install_hooks._codex_command_hook_hash("Stop", stop_group, stop_group["hooks"][0])
        self.assertEqual(
            state_after_override[stop_key],
            {"enabled": False, "trusted_hash": expected_hash},
        )

        # Rebinding from override-python back to sys.executable must ALSO preserve enabled=false via predecessor link
        with mock.patch.dict(os.environ, {"GHOST_ALICE_PYTHON": str(sys.executable)}, clear=False):
            self.assertEqual(install_hooks.install_hook("codex").legacy_status, "installed")
        rebound_back = self._read_settings("codex")["hooks"]["Stop"][0]
        expected_back_hash = install_hooks._codex_command_hook_hash("Stop", rebound_back, rebound_back["hooks"][0])
        state_after_back = tomllib.loads(config_toml.read_text(encoding="utf-8"))["hooks"]["state"]
        self.assertEqual(
            state_after_back[stop_key],
            {"enabled": False, "trusted_hash": expected_back_hash},
        )

    def test_round_trip_failure_aborts_before_modifying_codex_files(self) -> None:
        self._create_platform_dir("codex")
        config_toml = self.root / ".codex" / "config.toml"
        original_toml = b'[features]\nmulti_agent = true\n'
        config_toml.write_bytes(original_toml)

        with (
            mock.patch.object(install_hooks, "_resolve_hook_python_executable", return_value="/bin/sh"),
            self.assertRaisesRegex(RuntimeError, "round-trip"),
        ):
            install_hooks.install_hook("codex")

        self.assertEqual(config_toml.read_bytes(), original_toml)
        self.assertFalse(self._settings_path("codex").exists())


class DurableRecoveryJournalTest(IsolatedHookCase):
    """Recover after an interruption between writes to config.toml and hooks.json."""

    def test_uninstall_finalization_failure_restores_both_published_files(self) -> None:
        config = self._create_platform_dir("codex") / "config.toml"
        install_hooks.install_hook("codex")
        settings = self._settings_path("codex")
        original = [p.read_bytes() for p in (config, settings)]
        with mock.patch.object(install_hooks, "_finalize_hook_transaction_journal", side_effect=OSError("commit failed")):
            result = install_hooks.uninstall_hook("codex")
        self.assertEqual(result.legacy_status, "error")
        self.assertEqual([p.read_bytes() for p in (config, settings)], original)
        self.assertFalse(install_hooks._hook_transaction_journal_path("codex").exists())

    def test_uninstall_rollback_preserves_external_edits_and_journal(self) -> None:
        config = self._create_platform_dir("codex") / "config.toml"
        install_hooks.install_hook("codex")
        edited = b"# user edit\n"

        def fail_after_edit(*args, **kwargs):
            config.write_bytes(edited)
            raise OSError("commit failed")

        with mock.patch.object(install_hooks, "_finalize_hook_transaction_journal", side_effect=fail_after_edit):
            result = install_hooks.uninstall_hook("codex")
        self.assertEqual(result.legacy_status, "error")
        self.assertEqual(config.read_bytes(), edited)
        self.assertEqual(install_hooks.recover_incomplete_hook_transaction("codex")["status"], "drifted")

    def test_uninstall_failed_settings_restore_keeps_recoverable_journal(self) -> None:
        config = self._create_platform_dir("codex") / "config.toml"
        install_hooks.install_hook("codex")
        settings = self._settings_path("codex")
        original = [p.read_bytes() for p in (config, settings)]
        write = runtime_config.atomic_write.write_bytes

        def deny_settings_restore(path, content, **kwargs):
            if path == settings and content == original[1]:
                raise OSError("settings restore failed")
            write(path, content, **kwargs)

        with (
            mock.patch.object(install_hooks, "_finalize_hook_transaction_journal", side_effect=OSError("commit failed")),
            mock.patch.object(runtime_config.atomic_write, "write_bytes", side_effect=deny_settings_restore),
        ):
            result = install_hooks.uninstall_hook("codex")
        self.assertEqual(result.legacy_status, "error")
        self.assertTrue(install_hooks._hook_transaction_journal_path("codex").exists())
        self.assertEqual(config.read_bytes(), original[0])
        self.assertEqual(install_hooks.recover_incomplete_hook_transaction("codex")["status"], "recovered")
        self.assertEqual([p.read_bytes() for p in (config, settings)], original)

    def test_rollback_checks_restored_bytes_before_retiring_journal(self) -> None:
        self._create_platform_dir("codex")
        install_hooks.install_hook("codex")
        settings = self._settings_path("codex")
        before = settings.read_bytes()
        restore = install_hooks._restore_settings_snapshot

        def skip_settings(path, *args):
            if path != settings:
                restore(path, *args)

        with (
            mock.patch.object(install_hooks, "_finalize_hook_transaction_journal", side_effect=OSError("commit failed")),
            mock.patch.object(install_hooks, "_restore_settings_snapshot", side_effect=skip_settings),
        ):
            result = install_hooks.uninstall_hook("codex")
        self.assertEqual(result.legacy_status, "error")
        self.assertEqual(install_hooks.recover_incomplete_hook_transaction("codex")["status"], "recovered")
        self.assertEqual(settings.read_bytes(), before)

    def test_install_locations_persistence_failure_rolls_back_all_three_files(self) -> None:
        config = self._create_platform_dir("codex") / "config.toml"
        settings = self._settings_path("codex")
        original = b'[features]\nmulti_agent = true\n'
        config.write_bytes(original)
        save = runtime_config.save_config

        def fail_after_locations(patch, **kwargs):
            path = save(patch, **kwargs)
            if "install_locations" in patch:
                raise OSError("locations write failed")
            return path

        with (
            mock.patch.object(runtime_config, "save_config", side_effect=fail_after_locations),
            self.assertRaisesRegex(OSError, "locations write failed"),
        ):
            install_hooks.install_hook("codex")
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(settings.exists())
        self.assertFalse(runtime_config.config_path(self.root).exists())
        self.assertFalse(install_hooks._hook_transaction_journal_path("codex").exists())

    def test_hard_crash_after_install_locations_publication_restores_original_config(self) -> None:
        config = self._create_platform_dir("codex") / "config.toml"
        original = b'{"agent_visibility": {"profile":"minimal"}}\n'
        runtime = runtime_config.config_path(self.root)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_bytes(original)
        driver = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(SHARED_DIR)!r})\n"
            "import install_hooks, runtime_config\n"
            "save = runtime_config.save_config\n"
            "def crash(patch, **kwargs):\n"
            "    result = save(patch, **kwargs)\n"
            "    if 'install_locations' in patch: os._exit(97)\n"
            "    return result\n"
            "runtime_config.save_config = crash\n"
            "install_hooks.install_hook('codex')\n"
        )
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", driver], capture_output=True)
        self.assertEqual(proc.returncode, 97, proc.stderr)
        self.assertIn("codex", json.loads(runtime.read_bytes())["install_locations"])
        self.assertEqual(install_hooks.recover_incomplete_hook_transaction("codex")["status"], "recovered")
        self.assertEqual(runtime.read_bytes(), original)
        self.assertFalse(self._settings_path("codex").exists())
        self.assertFalse(config.exists())

    def test_mutators_recover_before_config_writes_or_node_validation(self) -> None:
        self._create_platform_dir("codex")
        runtime = runtime_config.config_path(self.root)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        before = b'{"agent_visibility":{"profile":"minimal"}}\n'
        after = b'{"agent_visibility":{"profile":"strict"}}\n'
        for action in ("retired", "addon", "cli"):
            with self.subTest(action=action):
                runtime.write_bytes(after)
                entry = install_hooks._build_transaction_file_entry(
                    "runtime_config", runtime, existed=True, before_bytes=before,
                    target_sha256=install_hooks._sha256_bytes(after),
                )
                journal = install_hooks._write_hook_transaction_journal("codex", "install", [entry])
                if action == "retired":
                    install_hooks.remove_retired_hooks(platform_key="codex")
                elif action == "addon":
                    install_hooks.remove_addon_hook("[addon:demo] observe", platform_key="codex")
                else:
                    with (
                        mock.patch.dict(os.environ, {"GHOST_ALICE_NODE": str(self.root / "missing" / "node")}),
                        mock.patch.object(sys, "argv", ["install_hooks.py", "--platform", "codex", "--visibility", "dynamic"]),
                    ):
                        self.assertEqual(install_hooks.main(), 1)
                self.assertEqual(runtime.read_bytes(), before)
                self.assertFalse(journal.exists())

    def test_hard_crash_between_codex_config_toml_and_hooks_json_recovers_consistently(self) -> None:
        self._create_platform_dir("codex")
        config_toml = self.root / ".codex" / "config.toml"
        hooks_json = self._settings_path("codex")
        original_toml = b'[features]\nmulti_agent = true\n'
        original_hooks = b'{"hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo pre-crash"}]}]}}\n'
        config_toml.write_bytes(original_toml)
        hooks_json.write_bytes(original_hooks)

        crash_driver = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(SHARED_DIR)!r})\n"
            "import install_hooks\n"
            "def _hard_kill(*args, **kwargs):\n"
            "    os._exit(99)\n"
            "install_hooks._write_settings = _hard_kill\n"
            "install_hooks.install_hook('codex')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", crash_driver],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 99, proc.stderr)

        journal = self.root / ".ghost-alice" / "install-state" / "hook-transaction-codex.json"
        self.assertTrue(journal.is_file(), "Expected durable journal after mid-commit hard kill")
        self.assertNotEqual(config_toml.read_bytes(), original_toml, "config.toml should have been written pre-crash")
        self.assertEqual(hooks_json.read_bytes(), original_hooks, "hooks.json should not have been written yet")

        # Read-only status detects incomplete transaction without mutating files
        crashed_toml_bytes = config_toml.read_bytes()
        status = install_hooks.check_status_detail("codex")
        self.assertIn("incomplete_transaction", status.details)
        self.assertEqual(status.details["incomplete_transaction"]["status"], "incomplete")
        self.assertEqual(config_toml.read_bytes(), crashed_toml_bytes)
        self.assertTrue(journal.is_file())

        # Active recovery restores consistent pre-crash snapshots and removes journal
        recovered = install_hooks.recover_incomplete_hook_transaction("codex")
        self.assertEqual(recovered["status"], "recovered")
        self.assertTrue(recovered["recovered"])
        self.assertIn(str(config_toml), recovered["restored_files"])
        self.assertEqual(config_toml.read_bytes(), original_toml)
        self.assertEqual(hooks_json.read_bytes(), original_hooks)
        self.assertFalse(journal.exists())

    def test_recovery_flags_external_drift_without_overwriting_user_edits(self) -> None:
        self._create_platform_dir("codex")
        config_toml = self.root / ".codex" / "config.toml"
        original_toml = b'[features]\nmulti_agent = true\n'
        config_toml.write_bytes(original_toml)

        crash_driver = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(SHARED_DIR)!r})\n"
            "import install_hooks\n"
            "install_hooks._write_settings = lambda *a, **kw: os._exit(98)\n"
            "install_hooks.install_hook('codex')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", crash_driver],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 98, proc.stderr)

        user_edit = b'[features]\nmulti_agent = false\n# user edit after crash\n'
        config_toml.write_bytes(user_edit)
        journal = self.root / ".ghost-alice" / "install-state" / "hook-transaction-codex.json"
        self.assertTrue(journal.is_file())

        result = install_hooks.recover_incomplete_hook_transaction("codex")
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["recovered"])
        self.assertIn(str(config_toml), result["drifted_files"])
        self.assertEqual(config_toml.read_bytes(), user_edit)
        self.assertTrue(journal.is_file())


class NodeCellarSymlinkAndMissingFallbackTest(IsolatedHookCase):
    """Cellar-to-stable symlink rewrite & missing-registration PATH fallback recovery."""

    def test_valid_explicit_node_wins_over_valid_registration_in_all_consumers(self) -> None:
        name = "node.exe" if os.name == "nt" else "node"
        registered = self._fake_node(name, subdir="registered")
        chosen = self._fake_node(name, subdir="chosen")
        for platform in ("claude", "codex"):
            runtime_config.save_config({"hook_runtime": {"node": {platform: str(registered)}}}, home=self.root)
            env = dict(os.environ, GHOST_ALICE_NODE=str(chosen), PATH=str(registered.parent),
                       GHOST_ALICE_PLATFORM=platform, NODE_REPL_NODE_PATH=str(registered))
            with self.subTest(platform=platform), mock.patch.dict(os.environ, env):
                binding = runtime_resolver.resolve_node_runtime(platform=platform, env=env)
                self.assertEqual(binding.selection_source, "explicit_env")
                self.assertEqual(install_hooks._resolve_node_runtime(platform), binding.launch_path)
                self.assertEqual(hook_profile_gate._resolve_dynamic_hook_node(
                    [runtime_config.HOOK_NODE_SENTINEL], env), chosen.resolve())
                diag = install_doctor._node_runtime_diagnostic(
                    strict=True, platform=platform, ghost_alice_root=self.root / ".ghost-alice", env=env,
                )
                self.assertEqual(diag["selection_source"], binding.selection_source)
                self.assertEqual(diag["resolved_path"], binding.resolved_path)
                self.assertEqual(diag["selected_provider"], binding.selected_provider)

    def test_invalid_explicit_node_blocks_valid_registration_and_path_for_every_consumer(self) -> None:
        name = "node.exe" if os.name == "nt" else "node"
        registered = self._fake_node(name)
        invalid = self._fake_node("another-runtime", subdir="invalid")
        for platform in ("claude", "codex"):
            runtime_config.save_config({"hook_runtime": {"node": {platform: str(registered)}}}, home=self.root)
            for selection, status in ((self.root / "missing" / name, "missing"), (invalid, "incompatible")):
                env = dict(os.environ, GHOST_ALICE_NODE=str(selection), PATH=str(registered.parent),
                           GHOST_ALICE_PLATFORM=platform, NODE_REPL_NODE_PATH=str(registered))
                with self.subTest(platform=platform, selection=selection), mock.patch.dict(os.environ, env):
                    binding = runtime_resolver.resolve_node_runtime(platform=platform, env=env)
                    self.assertEqual(binding.registered_status, status)
                    self.assertFalse(binding.selected_provider)
                    self.assertIsNone(install_hooks._resolve_node_runtime(platform))
                    diag = install_doctor._node_runtime_diagnostic(
                        strict=True, platform=platform, ghost_alice_root=self.root / ".ghost-alice", env=env,
                    )
                    with self.subTest(consumer="doctor"):
                        self.assertEqual(diag["status"], install_doctor.STATUS_ERROR)
                        self.assertEqual(diag["selection_source"], "explicit_env")
                        self.assertEqual(diag["registered_status"], status)
                        self.assertFalse(diag["selected_provider"])
                    with self.subTest(consumer="candidates"):
                        self.assertEqual(runtime_config.node_runtime_candidates(env, platform), [])
                    with self.subTest(consumer="gate"), self.assertRaises(hook_profile_gate.HookCommandRejected):
                        hook_profile_gate._resolve_dynamic_hook_node([runtime_config.HOOK_NODE_SENTINEL], env)
                    with self.subTest(consumer="legacy gate"), self.assertRaises(hook_profile_gate.HookCommandRejected):
                        hook_profile_gate.assert_allowed_command([str(registered), "--platform", platform], [], env=env)

    @unittest.skipIf(os.name == "nt", "POSIX Homebrew Cellar symlink test")
    def test_persist_node_runtime_rewrites_cellar_path_to_stable_symlink(self) -> None:
        cellar_node = self.root / "homebrew" / "Cellar" / "node" / "22.1.0" / "bin" / "node"
        cellar_node.parent.mkdir(parents=True, exist_ok=True)
        cellar_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        _make_executable(cellar_node)
        stable_link = self.root / "homebrew" / "bin" / "node"
        stable_link.parent.mkdir(parents=True, exist_ok=True)
        stable_link.symlink_to(cellar_node)

        runtime_config.save_config(
            {"hook_runtime": {"node": {"claude": str(cellar_node)}}},
            home=self.root,
        )
        self.assertEqual(
            install_hooks._raw_registered_node_runtime("claude"),
            str(cellar_node),
        )

        # Persisting stable_link (pointing to same resolved file as cellar_node) MUST update config.json!
        self.assertTrue(install_hooks._persist_node_runtime("claude", stable_link))
        cfg = runtime_config.load_config(env={}, home=self.root)
        self.assertEqual(cfg["hook_runtime"]["node"]["claude"], str(stable_link))
        self.assertNotIn("Cellar", cfg["hook_runtime"]["node"]["claude"])

        # Second call with same stable_link is idempotent
        self.assertFalse(install_hooks._persist_node_runtime("claude", stable_link))

    def test_missing_registered_node_recovers_on_install_while_doctor_reports_drift_before_repair(self) -> None:
        self._create_platform_dir("claude")
        ghost_root = self.root / ".ghost-alice"
        missing_node = self.root / "removed-node-dir" / ("node.exe" if os.name == "nt" else "node")
        path_node = self._fake_node("node.exe" if os.name == "nt" else "node", subdir="valid-path-node")
        runtime_config.save_config(
            {"hook_runtime": {"node": {"claude": str(missing_node)}}},
            home=self.root,
        )

        with (
            mock.patch.dict(os.environ, {"GHOST_ALICE_NODE": "", "NODE_REPL_NODE_PATH": ""}, clear=False),
            mock.patch.object(install_doctor.shutil, "which", return_value=str(path_node)),
            mock.patch.object(install_hooks.shutil, "which", return_value=str(path_node)),
        ):
            # Before repair: doctor reports registered_missing=True and fallback_available=True
            diag_before = install_doctor._node_runtime_diagnostic(
                strict=True,
                platform="claude",
                ghost_alice_root=ghost_root,
            )
            self.assertEqual(diag_before["status"], install_doctor.STATUS_ERROR)
            self.assertTrue(diag_before["registered_missing"])
            self.assertTrue(diag_before["fallback_available"])

            # During install_hook: recovers by selecting and persisting valid non-ephemeral PATH fallback
            status = install_hooks.install_hook("claude")
            self.assertEqual(status.legacy_status, "installed")
            cfg = runtime_config.load_config(env={}, home=self.root)
            self.assertEqual(Path(cfg["hook_runtime"]["node"]["claude"]).resolve(), path_node.resolve())

            # After repair: doctor reports OK and registered_missing=False
            diag_after = install_doctor._node_runtime_diagnostic(
                strict=True,
                platform="claude",
                ghost_alice_root=ghost_root,
            )
            self.assertEqual(diag_after["status"], install_doctor.STATUS_OK)
            self.assertFalse(diag_after["registered_missing"])

    def test_missing_explicit_ghost_alice_node_consistent_between_resolver_and_doctor(self) -> None:
        ghost_root = self.root / ".ghost-alice"
        ghost_root.mkdir(parents=True, exist_ok=True)
        path_node = self._fake_node("node.exe" if os.name == "nt" else "node", subdir="path-bin")
        missing_explicit = self.root / "nonexistent-explicit" / "node"

        with mock.patch.object(install_doctor.shutil, "which", return_value=str(path_node)):
            diag = install_doctor._node_runtime_diagnostic(
                strict=True,
                platform="claude",
                ghost_alice_root=ghost_root,
                env={"PATH": str(path_node.parent), "GHOST_ALICE_NODE": str(missing_explicit)},
            )
        self.assertEqual(diag["status"], install_doctor.STATUS_ERROR)
        self.assertEqual(diag["selection_source"], "explicit_env")
        self.assertEqual(diag["registered_status"], "missing")
        self.assertTrue(diag["registered_missing"])
        self.assertTrue(diag["fallback_available"])


if __name__ == "__main__":
    unittest.main()

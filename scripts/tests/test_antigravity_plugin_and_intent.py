"""Test Antigravity plugin installation, project hooks, transcript handling and host instructions."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "_shared") not in sys.path:
    sys.path.insert(0, str(ROOT / "_shared"))

from scripts.tests.test_ag_reply import PROMPT, reply, user

INSTALLER_MODULES = frozenset({
    "install_hooks", "addon_installer", "addon_uninstall", "addon_registry", "addon_migration",
    "install_transaction", "installer_source_update", "installer_assets", "install_state_writer",
    "uninstall_cleanup", "retired_assets", "install_doctor", "context_gateway_install", "context_gateway_plan",
    "context_gateway_inventory", "context_gateway_transaction", "context_gateway_platform",
    "context_gateway_model", "hash_utils", "addon_skill_permissions", "commands_sync", "encoding_guard",
    "pending_manifest_writer", "installer_assets_cli", "agent_visibility_cli",
    "installer", "installer_testing", "gateway_testing",
})


def _install_global_intent(home: Path) -> Path:
    bin_dir = home / ".ghost-alice" / "adapters" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "intent.py"
    shutil.copyfile(ROOT / "platforms/antigravity/intent.py", script)
    for source in ("_shared", "session-intent-analyzer/scripts"):
        target = bin_dir.parent / "skills" / source
        if not target.exists():
            shutil.copytree(
                ROOT / source,
                target,
                ignore=shutil.ignore_patterns("test_*", "tests", "__pycache__"),
            )
    return script


class AntigravityPluginTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.intent_script = self.home / ".ghost-alice" / "adapters" / "bin" / "intent.py"
        self.common_gov = self.home / ".ghost-alice" / "adapters" / "common-governance.md"

    def _write_rendered(self, files: dict[str, bytes]) -> None:
        for rel, content in files.items():
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def test_render_plugin_files_layout_and_direct_python_commands(self):
        from platforms.antigravity import plugin

        self.assertEqual(plugin.PLUGIN_NAME, "ghost-alice")
        self.assertEqual(plugin.PLUGIN_REL_ROOT, ".gemini/config/plugins/ghost-alice")

        custom_py = self.home / "한 글 'python3'"
        files = plugin.render_plugin_files(
            self.home,
            intent_script=self.intent_script,
            common_governance_path=self.common_gov,
            version="0.9.0",
            python_executable=custom_py,
        )
        expected_keys = {
            f"{plugin.PLUGIN_REL_ROOT}/plugin.json",
            f"{plugin.PLUGIN_REL_ROOT}/skills/ghost-alice/SKILL.md",
            f"{plugin.PLUGIN_REL_ROOT}/rules/ghost-alice.md",
            f"{plugin.PLUGIN_REL_ROOT}/hooks.json",
        }
        self.assertEqual(set(files.keys()), expected_keys)

        manifest = json.loads(files[f"{plugin.PLUGIN_REL_ROOT}/plugin.json"].decode("utf-8"))
        self.assertEqual(manifest["name"], "ghost-alice")
        self.assertEqual(manifest["version"], "0.9.0")
        self.assertTrue(isinstance(manifest["description"], str) and manifest["description"].strip())
        for ignored_key in ("hooks", "rules", "skills"):
            self.assertNotIn(ignored_key, manifest)

        hooks_doc = json.loads(files[f"{plugin.PLUGIN_REL_ROOT}/hooks.json"].decode("utf-8"))
        self.assertEqual(set(hooks_doc.keys()), {"ghost-alice"})
        self.assertEqual(set(hooks_doc["ghost-alice"].keys()), {"SessionStart", "PreInvocation", "Stop"})
        for event in ("SessionStart", "PreInvocation", "Stop"):
            handlers = hooks_doc["ghost-alice"][event]
            self.assertEqual(len(handlers), 1)
            cmd = handlers[0]["command"]
            self.assertNotIn("/bin/sh", cmd)
            self.assertIn("-I", cmd)
            self.assertIn("-B", cmd)
            self.assertIn("-X", cmd)
            self.assertIn("utf8", cmd)
            self.assertIn("--global", cmd)
            self.assertIn("intent.py", cmd)

        skill_md = files[f"{plugin.PLUGIN_REL_ROOT}/skills/ghost-alice/SKILL.md"].decode("utf-8")
        rule_md = files[f"{plugin.PLUGIN_REL_ROOT}/rules/ghost-alice.md"].decode("utf-8")
        self.assertIn("common-governance.md", skill_md)
        self.assertIn("skills/", skill_md)
        self.assertIn("common-governance.md", rule_md)
        self.assertIn("trigger: always_on", rule_md)
        # Host instructions must leave shared policy to Core.
        for forbidden in ("Confirm the current input against the ledger", "distinguish user-said"):
            self.assertNotIn(forbidden, skill_md)
            self.assertNotIn(forbidden, rule_md)

    def test_validate_plugin_six_stages_and_readonly_config_json(self):
        from platforms.antigravity import plugin

        # Stage 1: missing files
        with mock.patch("shutil.which", return_value=None):
            missing_report = plugin.validate_plugin(self.home, check_agy=True)
        self.assertFalse(missing_report["files_present"])
        self.assertFalse(missing_report["structure_valid"])
        self.assertEqual(len(missing_report["missing_files"]), 4)
        self.assertEqual(missing_report["config_registered"], "config_missing")
        self.assertEqual(missing_report["user_enabled"], "unknown")
        self.assertEqual(missing_report["surface_loaded"], "unknown")
        self.assertEqual(missing_report["hook_executed"], "unknown")
        self.assertEqual(missing_report["agy_cli"], "not_installed")
        config_path = self.home / ".gemini" / "config" / "config.json"
        self.assertFalse(config_path.exists())

        # Install valid plugin files
        files = plugin.render_plugin_files(
            self.home,
            intent_script=self.intent_script,
            common_governance_path=self.common_gov,
            version="0.9.0",
        )
        self._write_rendered(files)

        # Missing config.json -> never created
        with mock.patch("shutil.which", return_value=None):
            r_no_cfg = plugin.validate_plugin(self.home, check_agy=True)
        self.assertTrue(r_no_cfg["files_present"])
        self.assertEqual(r_no_cfg["missing_files"], [])
        self.assertTrue(r_no_cfg["structure_valid"])
        self.assertEqual(r_no_cfg["config_registered"], "config_missing")
        self.assertEqual(r_no_cfg["user_enabled"], "unknown")
        self.assertEqual(r_no_cfg["surface_loaded"], "unknown")
        self.assertEqual(r_no_cfg["hook_executed"], "unknown")
        self.assertFalse(config_path.exists())

        # Unregistered, enabled, disabled, unreadable config.json -> NEVER mutated
        cases = [
            (b'{"plugins": {"other": {"enabled": true}}}\n', "unregistered", "unregistered"),
            (b'{"plugins": {"ghost-alice": {"enabled": true}}}\n', "registered", "enabled"),
            (b'{"plugins": {"ghost-alice": {"enabled": false}}}\n', "registered", "disabled"),
            (b'{"plugins": {"ghost-alice": {}}}\n', "registered", "unknown"),
            (b"{not valid json", "config_unreadable", "unknown"),
            (b'{"plugins": {}, "plugins": {}}\n', "config_unreadable", "unknown"),
        ]
        for raw, exp_reg, exp_enabled in cases:
            with self.subTest(exp_reg=exp_reg, exp_enabled=exp_enabled):
                config_path.write_bytes(raw)
                before_digest = hashlib.sha256(raw).hexdigest()
                report = plugin.validate_plugin(self.home, check_agy=False)
                self.assertTrue(report["files_present"])
                self.assertTrue(report["structure_valid"])
                self.assertEqual(report["config_registered"], exp_reg)
                self.assertEqual(report["user_enabled"], exp_enabled)
                self.assertEqual(report["surface_loaded"], "unknown")
                self.assertEqual(report["hook_executed"], "unknown")
                self.assertEqual(report["agy_cli"], "skipped")
                self.assertEqual(hashlib.sha256(config_path.read_bytes()).hexdigest(), before_digest)

    def test_validate_plugin_rejects_bad_structure_symlinks_duplicate_keys_and_shell_wrapper(self):
        from platforms.antigravity import plugin

        files = plugin.render_plugin_files(
            self.home,
            intent_script=self.intent_script,
            common_governance_path=self.common_gov,
            version="0.9.0",
        )
        self._write_rendered(files)

        # Duplicate JSON key in plugin.json
        manifest_path = self.home / plugin.PLUGIN_REL_ROOT / "plugin.json"
        original_manifest = manifest_path.read_bytes()
        for filename in ("plugin.json", "hooks.json"):
            document = manifest_path.with_name(filename)
            original = document.read_bytes()
            for raw, reason in ((b"null", "not_object"), (b"[]", "not_object"),
                                (b"{", "invalid:JSONDecodeError"), (b"\xff", "invalid:UnicodeDecodeError"),
                                (b'{"a":0,"a":1}', "invalid:ValueError")):
                with self.subTest(filename=filename, raw=raw):
                    document.write_bytes(raw)
                    result = plugin.validate_plugin(self.home, check_agy=False)
                    self.assertEqual(result["structure_errors"], [f"{filename}:{reason}"])
            document.write_bytes(original)
        manifest_path.write_bytes(b'{"name":"ghost-alice","name":"ghost-alice","version":"0.9.0"}\n')
        report = plugin.validate_plugin(self.home, check_agy=False)
        self.assertTrue(report["files_present"])
        self.assertFalse(report["structure_valid"])
        manifest_path.write_bytes(original_manifest)

        # /bin/sh -c hook command rejected
        hooks_path = self.home / plugin.PLUGIN_REL_ROOT / "hooks.json"
        original_hooks = hooks_path.read_bytes()
        bad_hooks = {
            "ghost-alice": {
                "SessionStart": [{"type": "command", "command": "/bin/sh -c 'python3 intent.py --global'", "timeout": 5}],
                "PreInvocation": [{"type": "command", "command": "/bin/sh -c 'python3 intent.py --global'", "timeout": 5}],
                "Stop": [{"type": "command", "command": "/bin/sh -c 'python3 intent.py --global'", "timeout": 5}],
            }
        }
        hooks_path.write_text(json.dumps(bad_hooks), encoding="utf-8")
        report = plugin.validate_plugin(self.home, check_agy=False)
        self.assertFalse(report["structure_valid"])

        # Missing -X utf8 rejected
        no_utf8 = {
            "ghost-alice": {
                ev: [{"type": "command", "command": f"{sys.executable} -I -B {self.intent_script} --global", "timeout": 5}]
                for ev in ("SessionStart", "PreInvocation", "Stop")
            }
        }
        hooks_path.write_text(json.dumps(no_utf8), encoding="utf-8")
        report = plugin.validate_plugin(self.home, check_agy=False)
        self.assertFalse(report["structure_valid"])
        hooks_path.write_bytes(original_hooks)

        # Symlinked plugin file rejected
        if os.name == "posix":
            rule_path = self.home / plugin.PLUGIN_REL_ROOT / "rules" / "ghost-alice.md"
            outside = self.home / "outside.md"
            outside.write_text("external\n", encoding="utf-8")
            rule_path.unlink()
            rule_path.symlink_to(outside)
            report = plugin.validate_plugin(self.home, check_agy=False)
            self.assertFalse(report["structure_valid"])

    def test_validate_plugin_optional_agy_cli_check(self):
        from platforms.antigravity import plugin

        files = plugin.render_plugin_files(
            self.home,
            intent_script=self.intent_script,
            common_governance_path=self.common_gov,
            version="0.9.0",
        )
        self._write_rendered(files)
        fake_proc = subprocess.CompletedProcess(
            args=["/usr/local/bin/agy", "plugin", "validate"],
            returncode=0,
            stdout='{"name":"ghost-alice","findings":[]}',
            stderr="",
        )
        with mock.patch("shutil.which", return_value="/usr/local/bin/agy"), \
             mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
            report = plugin.validate_plugin(self.home, check_agy=True)
        self.assertIsInstance(report["agy_cli"], dict)
        self.assertEqual(report["agy_cli"]["status"], "passed")
        self.assertEqual(report["agy_cli"]["returncode"], 0)
        self.assertEqual(report["agy_cli"]["report"]["name"], "ghost-alice")
        called_args = run_mock.call_args.args[0]
        self.assertEqual(called_args[:3], ["/usr/local/bin/agy", "plugin", "validate"])
        self.assertIn("--json", called_args)

    def test_validate_plugin_accepts_windows_rendered_direct_python_commands(self):
        from pathlib import PureWindowsPath
        from platforms.antigravity import plugin

        win_home = PureWindowsPath(r"C:\Users\사용자")
        win_py = r"C:\Users\사용자\Programs\Python314\python.exe"
        win_intent = PureWindowsPath(r"C:\Users\사용자\.ghost-alice\adapters\bin\intent.py")
        win_gov = PureWindowsPath(r"C:\Users\사용자\.ghost-alice\adapters\common-governance.md")
        with mock.patch.object(os, "name", "nt"):
            files = plugin.render_plugin_files(
                win_home,
                intent_script=win_intent,
                common_governance_path=win_gov,
                version="0.9.0",
                python_executable=win_py,
            )
        self._write_rendered(files)
        report = plugin.validate_plugin(self.home, check_agy=False)
        self.assertTrue(report["files_present"])
        self.assertTrue(report["structure_valid"], report["structure_errors"])


class AntigravityProjectHandlerTests(unittest.TestCase):
    def test_handler_uses_isolated_utf8_flags_and_preserves_posix_literals(self):
        from platforms.antigravity import project

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            py = root / "한 글 'python' $(exit 1)"
            script = root / "공백 dir" / "intent.py"
            entry = project.handler(script, os_name="posix", python_executable=py, extra_args=("--global",))
            self.assertEqual(entry["type"], "command")
            self.assertEqual(entry["timeout"], 5)
            cmd = entry["command"]
            self.assertNotIn("/bin/sh", cmd)
            import shlex
            tokens = shlex.split(cmd)
            self.assertEqual(tokens, [str(py), "-I", "-B", "-X", "utf8", str(script), "--global"])

    def test_handler_windows_quotes_korean_and_rejects_cmd_metacharacters(self):
        from platforms.antigravity import project

        py = r"C:\Users\사용자\Programs\Python314\python.exe"
        script = r"C:\Users\사용자\공백 경로\intent.py"
        entry = project.handler(PureWindowsPath(script), os_name="nt", python_executable=py, extra_args=("--global", "공백 한글 test"))
        cmd = entry["command"]
        self.assertEqual(
            cmd,
            f'"{py}" -I -B -X utf8 "{script}" --global "공백 한글 test"',
        )
        for bad in ('C:\\bad"quote\\python.exe', "C:\\bad%PATH%\\python.exe",
                    "C:\\bad!var!\\python.exe", "C:\\bad\r\\python.exe",
                    "C:\\bad\n\\python.exe", "C:\\bad\x07\\python.exe"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    project.handler(PureWindowsPath(script), os_name="nt", python_executable=bad)
        for bad_arg in ('bad"arg', "bad%VAR%", "bad!bang!", "bad\nline", "bad\x1bctrl"):
            with self.subTest(bad_arg=bad_arg):
                with self.assertRaises(ValueError):
                    project.handler(PureWindowsPath(script), os_name="nt", python_executable=py, extra_args=(bad_arg,))


class AntigravityIntentHardeningTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.home / "프로젝트 workspace"
        self.project.mkdir()
        self.agents_cwd = self.project / ".agents"
        self.agents_cwd.mkdir()
        self.sid = str(uuid.uuid4())
        self.logs = self.home / ".gemini" / "antigravity" / "brain" / self.sid / ".system_generated" / "logs"
        self.logs.mkdir(parents=True)
        self.transcript_full = self.logs / "transcript_full.jsonl"
        self.transcript_short = self.logs / "transcript.jsonl"
        self.ledger = self.home / "ledger"
        self.ghost = self.home / "ghost"
        self.coords = dict(root=self.ledger, platform="antigravity", session_id=self.sid)
        self.base_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("CODEX_", "GHOST_ALICE_", "PYTHONPATH"))
        }
        self.base_env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            GHOST_ALICE_GHOST_ROOT=str(self.ghost),
            GHOST_ALICE_SESSION_INTENT_ROOT=str(self.ledger),
        )

    def _payload(self, event: str = "PreInvocation", *, transcript: Path | None = None, **changes) -> dict:
        data = dict(
            hookEventName=event,
            workspacePaths=[str(self.project)],
            cwd=str(self.project),
            conversationId=self.sid,
            rootConversationId=self.sid,
            transcriptPath=str(transcript or self.transcript_full),
            lastUserInput=PROMPT,
        )
        if event == "PreInvocation":
            data.setdefault("invocationNum", 0)
            data.setdefault("initialNumSteps", 1)
        elif event == "Stop":
            data.setdefault("terminationReason", "NO_TOOL_CALL")
            data.setdefault("fullyIdle", True)
            data.setdefault("continuationActive", False)
            data.setdefault("executionNum", 0)
        data.update(changes)
        return data

    def _write_rows(self, path: Path, *rows) -> None:
        path.write_bytes(b"".join(json.dumps(row).encode("utf-8") + b"\n" for row in rows))

    def _audit_rows(self, session_id: str | None = None) -> list[dict]:
        sid = session_id or self.sid
        log_file = self.ghost / "session-logs" / "antigravity" / sid / "strict-hook-output.jsonl"
        if not log_file.is_file():
            return []
        return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_isolated_utf8_subprocess_from_agents_cwd(self):
        script = _install_global_intent(self.home)
        self.base_env.update(GHOST_ALICE_GHOST_ROOT=str(self.home / ".ghost-alice"),
                             GHOST_ALICE_SESSION_INTENT_ROOT=str(self.home / ".ghost-alice/session-intent"))
        # Plant hostile shadow modules in the .agents CWD
        (self.agents_cwd / "json.py").write_text("raise RuntimeError('cwd json imported')", encoding="utf-8")
        (self.agents_cwd / "binding_validation.py").write_text("raise RuntimeError('cwd bv imported')", encoding="utf-8")
        self._write_rows(self.transcript_full, user(0))
        payload = self._payload("PreInvocation")
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(script), "--global"],
            input=json.dumps(payload).encode("utf-8"),
            cwd=self.agents_cwd,
            env=self.base_env,
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stderr, b"")
        out = json.loads(proc.stdout.decode("utf-8"))
        self.assertIn("injectSteps", out)
        receipt = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(self.sid, receipt)
        self.assertNotIn(PROMPT, proc.stdout.decode("utf-8"))

    def test_source_checkout_isolated_utf8_subprocess_from_agents_cwd(self):
        # Running platforms/antigravity/intent.py directly from checkout under -I -B -X utf8
        self._write_rows(self.transcript_full, user(0))
        payload = self._payload("PreInvocation")
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "platforms/antigravity/intent.py"), "--global"],
            input=json.dumps(payload).encode("utf-8"),
            cwd=self.agents_cwd,
            env=self.base_env,
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stderr, b"")
        out = json.loads(proc.stdout.decode("utf-8"))
        self.assertIn("injectSteps", out)

    def test_session_start_flush_failure_keeps_pending_and_allows_preinvocation_receipt(self):
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))

        class FailingFlushStream(io.StringIO):
            def flush(self):
                raise OSError("broken pipe on SessionStart")

        start_payload = self._payload("SessionStart")
        fake_stdin = mock.Mock(buffer=io.BytesIO(json.dumps(start_payload).encode("utf-8")))
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", fake_stdin), \
             mock.patch.object(sys, "stdout", FailingFlushStream()):
            with self.assertRaises(OSError):
                intent.main()

        state = intent.read_receipt_delivery_state(self.ledger, self.sid, "session-start")
        self.assertIsNotNone(state)
        self.assertEqual(state["state"], "pending")

        # Because SessionStart never flushed stdout, PreInvocation must still emit a receipt!
        good_out = io.StringIO()
        pre_payload = self._payload("PreInvocation")
        fake_stdin2 = mock.Mock(buffer=io.BytesIO(json.dumps(pre_payload).encode("utf-8")))
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", fake_stdin2), \
             mock.patch.object(sys, "stdout", good_out):
            intent.main()
        parsed = json.loads(good_out.getvalue())
        self.assertIn("injectSteps", parsed)

    def test_symlink_transcript_rejected_and_workspace_samefile_supported(self):
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        if os.name == "posix":
            # Symlinking transcript.jsonl -> transcript_full.jsonl MUST be rejected
            self.transcript_short.symlink_to(self.transcript_full)
            with mock.patch.object(os, "environ", self.base_env):
                self.assertIsNone(intent._transcript_path(str(self.transcript_short), self.sid))
            # Workspace alias symlink matches via samefile()
            alias = self.home / "workspace-alias"
            alias.symlink_to(self.project, target_is_directory=True)
            self.assertTrue(intent._workspace_matches({"workspacePaths": [str(alias)]}, self.project))

    def test_generic_tool_output_clears_earlier_planner_response(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload("PreInvocation"), self.project)
            self._write_rows(
                self.transcript_full,
                user(0),
                reply(1, "progress before tool"),
                dict(step_index=2, type="GENERIC", content="tool output"),
            )
            intent.receive(self._payload("Stop"), self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])

    def test_binding_conflict_blocks_write_and_logs_metadata_only_audit(self):
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        bad_env = dict(self.base_env, GHOST_ALICE_PLATFORM="codex")
        with mock.patch.object(os, "environ", bad_env):
            out = intent.receive(self._payload("PreInvocation"), self.project)
        self.assertEqual(out, "")
        self.assertFalse(self.ledger.exists())
        rows = self._audit_rows()
        self.assertTrue(any(r.get("status") == "binding_conflict" for r in rows), rows)
        serialized = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("같은 요청", serialized)
        self.assertNotIn("둘째 줄", serialized)

    def test_migration_barrier_blocks_all_writes_and_audits(self):
        import ledger_access
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        dest_ledger = self.home / "ledger-next"
        ledger_access.write_migration_barrier(
            self.ghost,
            source_root=self.ledger,
            destination_root=dest_ledger,
            generation="gen-083-test",
            participants=["antigravity"],
            phase="blocking",
        )
        with mock.patch.object(os, "environ", self.base_env):
            self.assertEqual(intent.receive(self._payload("SessionStart"), self.project), "")
            self.assertEqual(intent.receive(self._payload("PreInvocation"), self.project), "")
            self.assertEqual(intent.receive(self._payload("Stop"), self.project), "")
        self.assertFalse(self.ledger.exists())
        rows = self._audit_rows()
        self.assertTrue(any(r.get("status") == "migration_barrier_active" for r in rows), rows)

    def test_session_identity_rejects_conflicting_payload_session_id(self):
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            # Conflicting session_id in PAYLOAD_KEYS must be rejected even with valid conversationId
            out = intent.receive(
                self._payload("PreInvocation", session_id=str(uuid.uuid4())),
                self.project,
            )
        self.assertEqual(out, "")
        self.assertFalse(self.ledger.exists())

    def test_windows_drive_case_and_slash_mixture_without_sibling_substitution(self):
        from platforms.antigravity import intent

        expected_full = Path(
            r"C:\Users\alice\.gemini\antigravity\brain"
            + "\\" + self.sid + r"\.system_generated\logs\transcript_full.jsonl"
        )
        expected_short = Path(
            r"C:\Users\alice\.gemini\antigravity\brain"
            + "\\" + self.sid + r"\.system_generated\logs\transcript.jsonl"
        )
        # Lowercase drive + backslashes / forward slashes match exact named file
        self.assertTrue(
            intent._logical_same_named_path(
                rf"c:\Users\alice\.gemini\antigravity\brain\{self.sid}\.system_generated\logs\transcript_full.jsonl",
                expected_full,
                windows_semantics=True,
            )
        )
        self.assertTrue(
            intent._logical_same_named_path(
                f"c:/Users/alice/.gemini/antigravity/brain/{self.sid}/.system_generated/logs/transcript_full.jsonl",
                expected_full,
                windows_semantics=True,
            )
        )
        # STRICTLY no sibling substitution (transcript.jsonl != transcript_full.jsonl)
        self.assertFalse(
            intent._logical_same_named_path(
                rf"c:\Users\alice\.gemini\antigravity\brain\{self.sid}\.system_generated\logs\transcript.jsonl",
                expected_full,
                windows_semantics=True,
            )
        )
        self.assertFalse(
            intent._logical_same_named_path(
                rf"c:\Users\alice\.gemini\antigravity\brain\{self.sid}\.system_generated\logs\transcript_full.jsonl",
                expected_short,
                windows_semantics=True,
            )
        )
        # Traversal rejected
        self.assertFalse(
            intent._logical_same_named_path(
                rf"c:\Users\alice\.gemini\antigravity\brain\{self.sid}\.system_generated\logs\..\logs\transcript_full.jsonl",
                expected_full,
                windows_semantics=True,
            )
        )

    def test_bounded_monotonic_transcript_flush_retry(self):
        from platforms.antigravity import intent

        self.assertEqual(intent._transcript_wait_budget_ms({}), 0)
        self.assertEqual(intent._transcript_wait_budget_ms({"GHOST_ALICE_TRANSCRIPT_WAIT_MS": "bad"}), 0)
        self.assertEqual(intent._transcript_wait_budget_ms({"GHOST_ALICE_TRANSCRIPT_WAIT_MS": "999999"}), 400)
        self.assertEqual(intent._transcript_wait_budget_ms({"GHOST_ALICE_TRANSCRIPT_WAIT_MS": "250"}), 250)

        # Create empty transcript first; background thread flushes USER_INPUT after 40ms
        self.transcript_full.write_bytes(b"")

        def delayed_flush():
            time.sleep(0.04)
            self._write_rows(self.transcript_full, user(0))

        env = dict(self.base_env, GHOST_ALICE_TRANSCRIPT_WAIT_MS="300")
        worker = threading.Thread(target=delayed_flush)
        worker.start()
        try:
            with mock.patch.object(os, "environ", env):
                receipt = intent.receive(self._payload("PreInvocation"), self.project)
        finally:
            worker.join(timeout=2)
        self.assertIn("session-intent-observation-receipt.v2", receipt)

    def test_receipt_delivery_pending_until_stdout_flush_succeeds(self):
        import ledger_access
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        payload = self._payload("PreInvocation")
        core = ledger_access.load_ledger()

        class FailingFlushStream(io.StringIO):
            def flush(self):
                raise OSError("simulated broken pipe on flush")

        failing_out = FailingFlushStream()
        stdin_buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        fake_stdin = mock.Mock(buffer=stdin_buf)
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", fake_stdin), \
             mock.patch.object(sys, "stdout", failing_out):
            with self.assertRaises(OSError):
                intent.main()

        events = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(events), 1)
        input_id = events[0]["input_event_id"]
        delivery = intent.read_receipt_delivery_state(self.ledger, self.sid, input_id)
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery["state"], "pending")

        # Now run a successful flush on a second turn and verify pending -> emitted (never confirmed)
        self._write_rows(self.transcript_full, user(0), reply(1, "ok"), user(2))
        payload2 = self._payload("PreInvocation")
        good_out = io.StringIO()
        stdin_buf2 = io.BytesIO(json.dumps(payload2).encode("utf-8"))
        fake_stdin2 = mock.Mock(buffer=stdin_buf2)
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", fake_stdin2), \
             mock.patch.object(sys, "stdout", good_out):
            intent.main()
        parsed_out = json.loads(good_out.getvalue())
        self.assertIn("injectSteps", parsed_out)
        events2 = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(events2), 2)
        input_id2 = events2[1]["input_event_id"]
        delivery2 = intent.read_receipt_delivery_state(self.ledger, self.sid, input_id2)
        self.assertIsNotNone(delivery2)
        self.assertEqual(delivery2["state"], "emitted")

    def test_canceled_and_error_stop_block_next_preinvocation_misrecovery(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        for reason, expected_disp in (("USER_CANCELED", "CANCELED"), ("ERROR", "FAILED")):
            with self.subTest(reason=reason):
                sid = str(uuid.uuid4())
                logs = self.home / ".gemini" / "antigravity" / "brain" / sid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                transcript = logs / "transcript_full.jsonl"
                coords = dict(root=self.ledger, platform="antigravity", session_id=sid)

                self._write_rows(transcript, user(0))
                with mock.patch.object(os, "environ", self.base_env):
                    intent.receive(
                        self._payload("PreInvocation", conversationId=sid, rootConversationId=sid, transcript=transcript),
                        self.project,
                    )
                    # Partial reply appears in transcript, then Stop reports USER_CANCELED or ERROR
                    self._write_rows(transcript, user(0), reply(1, "partial canceled answer"))
                    intent.receive(
                        self._payload(
                            "Stop",
                            conversationId=sid,
                            rootConversationId=sid,
                            transcript=transcript,
                            terminationReason=reason,
                            fullyIdle=True,
                            continuationActive=False,
                        ),
                        self.project,
                    )
                    self.assertEqual(core.reply_traces(**coords), [])
                    dispositions = intent.read_turn_dispositions(self.ledger, sid)
                    self.assertEqual(dispositions[0]["disposition"], expected_disp)

                    # Next user turn arrives: PreInvocation MUST NOT mis-recover canceled/failed turn 0!
                    self._write_rows(transcript, user(0), reply(1, "partial canceled answer"), user(2))
                    intent.receive(
                        self._payload("PreInvocation", conversationId=sid, rootConversationId=sid, transcript=transcript),
                        self.project,
                    )
                    self.assertEqual(core.reply_traces(**coords), [])

                    # Turn 2 completes cleanly on Stop -> ONLY turn 2 is recorded!
                    self._write_rows(
                        transcript,
                        user(0),
                        reply(1, "partial canceled answer"),
                        user(2),
                        reply(3, "clean turn 2 reply"),
                    )
                    intent.receive(
                        self._payload("Stop", conversationId=sid, rootConversationId=sid, transcript=transcript),
                        self.project,
                    )
                    traces = core.reply_traces(**coords)
                    self.assertEqual([(t["turn_id"], t["text"]) for t in traces], [("2", "clean turn 2 reply")])

    def test_continuation_active_leaves_unresolved_not_final_and_not_canceled(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload("PreInvocation"), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "intermediate continuation reply"))
            out = intent.receive(
                self._payload("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=True),
                self.project,
            )
            self.assertEqual(out, "")
            # Keep the turn unresolved until its final state is known.
            self.assertEqual(core.reply_traces(**self.coords), [])
            dispositions = intent.read_turn_dispositions(self.ledger, self.sid)
            self.assertEqual(dispositions[0]["disposition"], "UNRESOLVED")
            rows = self._audit_rows()
            self.assertTrue(
                any(r.get("status") == "continuation_active_unresolved" and r.get("details", {}).get("continuation_active") is True for r in rows),
                rows,
            )

            # Later, genuine final Stop with continuationActive=False resolves UNRESOLVED on the same turn
            self._write_rows(
                self.transcript_full,
                user(0),
                reply(1, "intermediate continuation reply"),
                reply(2, "final answer after continuation"),
            )
            intent.receive(
                self._payload("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=False),
                self.project,
            )
            traces = core.reply_traces(**self.coords)
            self.assertEqual([(t["turn_id"], t["text"]) for t in traces], [("0", "final answer after continuation")])
            self.assertEqual(intent.read_turn_dispositions(self.ledger, self.sid)[0]["disposition"], "RESOLVED")

    def test_truncated_designated_transcript_leaves_unresolved_without_sibling_substitution(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_short, user(0))
        self._write_rows(self.transcript_full, user(0), reply(1, "complete sibling reply"))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload("PreInvocation", transcript=self.transcript_short), self.project)
            # Designated transcript.jsonl is truncated while sibling transcript_full.jsonl is complete
            self._write_rows(
                self.transcript_short,
                user(0),
                reply(1, "truncated...", truncated_fields=["content"]),
            )
            intent.receive(self._payload("Stop", transcript=self.transcript_short), self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])
            rows = self._audit_rows()
            self.assertTrue(any(r.get("status") == "transcript_truncated_unresolved" for r in rows), rows)

    def test_same_turn_pending_receipt_reemitted_without_duplicate_turn(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        payload = self._payload("PreInvocation", invocationNum=0, initialNumSteps=1)

        class _FailFlush(io.StringIO):
            def flush(self):
                raise BrokenPipeError("broken stdout pipe")

        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", _FailFlush()):
            with self.assertRaises(BrokenPipeError):
                intent.main()

        inputs_after_fail = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(inputs_after_fail), 1)
        input_id = inputs_after_fail[0]["input_event_id"]
        self.assertEqual(intent.read_receipt_delivery_state(self.ledger, self.sid, input_id)["state"], "pending")

        # Same-turn PreInvocation retry must re-emit the SAME input_event_id and mark emitted without duplicate turn.
        good_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", good_out):
            intent.main()

        emitted = json.loads(good_out.getvalue())
        self.assertIn("injectSteps", emitted)
        self.assertIn(input_id, emitted["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(intent.read_receipt_delivery_state(self.ledger, self.sid, input_id)["state"], "emitted")
        inputs_after_retry = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(inputs_after_retry), 1)

        # A third retry after emitted must stay inert.
        third_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", third_out):
            intent.main()
        self.assertEqual(json.loads(third_out.getvalue()), {})

    def test_invocation_num_and_initial_num_steps_reject_stale_turn_until_new_user_flushes(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        # Transcript currently only contains prior Turn 0 (user step 0 + reply step 1) with identical prompt.
        self._write_rows(self.transcript_full, user(0), reply(1, "prior answer"))

        # Without wait budget, PreInvocation(invocationNum=0, initialNumSteps=3) MUST NOT bind stale step 0.
        with mock.patch.object(os, "environ", self.base_env):
            msg = intent.receive(
                self._payload("PreInvocation", invocationNum=0, initialNumSteps=3),
                self.project,
            )
            self.assertEqual(msg, "")
            self.assertFalse((self.ledger / "ghost-state.sqlite3").exists())

        # Within the wait budget, delayed flush of Turn 1 (user step 2) lets PreInvocation bind step 2 cleanly.
        env_wait = dict(self.base_env, GHOST_ALICE_TRANSCRIPT_WAIT_MS="350")
        def _flush_turn_1():
            time.sleep(0.06)
            self._write_rows(self.transcript_full, user(0), reply(1, "prior answer"), user(2))
        writer = threading.Thread(target=_flush_turn_1, daemon=True)
        writer.start()
        try:
            with mock.patch.object(os, "environ", env_wait):
                msg = intent.receive(
                    self._payload("PreInvocation", invocationNum=0, initialNumSteps=3),
                    self.project,
                )
        finally:
            writer.join(timeout=2)
        self.assertIn("session-intent-observation-receipt.v2", msg)
        observed = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual([e["link_key"] for e in observed], ["antigravity:user:2"])

    def test_stop_requires_explicit_continuation_and_complete_middle_rows(self):
        from platforms.antigravity import intent
        import ledger_access

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload(), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "incomplete"))
            stop = self._payload("Stop")
            del stop["continuationActive"]
            intent.receive(stop, self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])
            self._write_rows(self.transcript_full, user(0), reply(1, "cut", truncated_fields=["content"]),
                             reply(2, "last row"))
            intent.receive(self._payload("Stop"), self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])

    def test_missing_transcript_on_limit_prevents_recovery_when_transcript_returns(self):
        from platforms.antigravity import intent
        import ledger_access

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload(), self.project)
            self.transcript_full.unlink()
            intent.receive(self._payload("Stop", terminationReason="MAX_INVOCATIONS"), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "partial"), user(2))
            intent.receive(self._payload(initialNumSteps=3), self.project)
            self.assertEqual(ledger_access.load_ledger().reply_traces(**self.coords), [])

    def test_corrupt_disposition_cannot_authorize_recovery(self):
        from platforms.antigravity import intent
        import ledger_access

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload(), self.project)
            intent.receive(self._payload("Stop", terminationReason="ERROR"), self.project)
            from contextlib import closing
            with closing(sqlite3.connect(self.ledger / "session-checks.sqlite3")) as db, db:
                db.execute("UPDATE checks SET value='bad' WHERE key LIKE ?", (intent.TURN_DISPOSITION_PREFIX + "%",))
            self._write_rows(self.transcript_full, user(0), reply(1, "partial"), user(2))
            intent.receive(self._payload(initialNumSteps=3), self.project)
            self.assertEqual(ledger_access.load_ledger().reply_traces(**self.coords), [])

    def test_late_final_replaces_only_the_unresolved_candidate(self):
        from platforms.antigravity import intent
        import ledger_access

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", dict(self.base_env, GHOST_ALICE_TRANSCRIPT_WAIT_MS="300")):
            intent.receive(self._payload(), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "partial"))
            intent.receive(self._payload("Stop", fullyIdle=False), self.project)
            def flush(_delay):
                self._write_rows(self.transcript_full, user(0), reply(1, "partial"), reply(2, "late final"))
            with mock.patch.object(intent.time, "sleep", side_effect=flush):
                intent.receive(self._payload("Stop"), self.project)
            self.assertEqual([r["text"] for r in ledger_access.load_ledger().reply_traces(**self.coords)], ["late final"])

    def test_late_stop_cannot_confirm_an_older_turn_after_the_next_input(self):
        from platforms.antigravity import intent
        import ledger_access

        with mock.patch.object(os, "environ", self.base_env):
            self._write_rows(self.transcript_full, user(0))
            intent.receive(self._payload(), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "partial"), user(2))
            intent.receive(self._payload(initialNumSteps=3), self.project)
            self._write_rows(self.transcript_short, user(0), reply(1, "partial"))
            intent.receive(self._payload("Stop", transcript=self.transcript_short), self.project)
            self.assertEqual(ledger_access.load_ledger().reply_traces(**self.coords), [])

    def test_failed_stop_during_transcript_wait_cannot_be_overridden(self):
        from platforms.antigravity import intent
        import ledger_access

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", dict(self.base_env, GHOST_ALICE_TRANSCRIPT_WAIT_MS="400")):
            intent.receive(self._payload(), self.project)
            def publish_failure(_delay):
                self._write_rows(self.transcript_full, user(0), reply(1, "partial"))
                intent.receive(self._payload("Stop", terminationReason="ERROR"), self.project)
            with mock.patch.object(intent.time, "sleep", side_effect=publish_failure):
                intent.receive(self._payload("Stop"), self.project)
            self.assertEqual(intent.read_turn_dispositions(self.ledger, self.sid)[0]["disposition"], "FAILED")
            self.assertEqual(ledger_access.load_ledger().reply_traces(**self.coords), [])

    def test_committed_reply_blocks_late_failure_even_before_resolved_marker(self):
        from platforms.antigravity import intent
        import ledger_access

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload(), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "completed"))
            with mock.patch.object(intent, "_record_turn_disposition"):
                intent.receive(self._payload("Stop"), self.project)
            intent.receive(self._payload("Stop", terminationReason="ERROR"), self.project)
            self.assertEqual(len(ledger_access.load_ledger().reply_traces(**self.coords)), 1)
            self.assertNotIn(0, intent.read_turn_dispositions(self.ledger, self.sid))

    def test_delivery_recheck_failure_has_no_injection_or_traceback(self):
        from platforms.antigravity import intent
        import session_check_cache

        with mock.patch.object(os, "environ", self.base_env), mock.patch.object(sys, "stdout", io.StringIO()) as output:
            _, ctx = intent._receive_with_context(self._payload("SessionStart"), self.project)
            with mock.patch.object(session_check_cache, "_connect", side_effect=sqlite3.OperationalError("locked")):
                intent._emit_pending(ctx, {"receipt": 1})
            self.assertEqual(output.getvalue(), "{}\n")
            self.assertEqual(intent.read_receipt_delivery_state(self.ledger, self.sid, "session-start")["state"], "pending")

    def test_overlapping_project_and_global_receipts_emit_once(self):
        from platforms.antigravity import intent

        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env), mock.patch.object(sys, "stdout", io.StringIO()) as output:
            _, project = intent._receive_with_context(self._payload(), self.project)
            _, global_ctx = intent._receive_with_context(self._payload(), None)
            self.assertIsNotNone(project)
            self.assertIsNotNone(global_ctx)
            intent._emit_pending(project, {"receipt": 1})
            intent._emit_pending(global_ctx, {"receipt": 2})
            self.assertEqual([json.loads(row) for row in output.getvalue().splitlines()], [{"receipt": 1}, {}])

    def test_stale_pending_cannot_replace_emitted(self):
        from platforms.antigravity import intent
        with mock.patch.object(os, "environ", self.base_env):
            _, ctx = intent._receive_with_context(self._payload("SessionStart"), self.project)
            intent._mark_receipt_emitted(ctx)
            intent._record_receipt_state(self.ledger, self.sid, ctx["delivery_key"], state="pending",
                                         event=ctx["event"], receipt_digest=ctx["receipt_digest"])
            state = intent.read_receipt_delivery_state(self.ledger, self.sid, ctx["delivery_key"])
            self.assertEqual(state["state"], "emitted")

    def test_stop_requires_explicit_no_tool_call_and_fully_idle_true(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(self._payload("PreInvocation", invocationNum=0, initialNumSteps=1), self.project)
            self._write_rows(self.transcript_full, user(0), reply(1, "final answer"))

            # Omitted terminationReason or omitted fullyIdle must leave UNRESOLVED (not finalized).
            stop_missing_reason = self._payload("Stop")
            stop_missing_reason.pop("terminationReason", None)
            stop_missing_reason["fullyIdle"] = True
            intent.receive(stop_missing_reason, self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])

            stop_missing_idle = self._payload("Stop", terminationReason="NO_TOOL_CALL")
            stop_missing_idle.pop("fullyIdle", None)
            intent.receive(stop_missing_idle, self.project)
            self.assertEqual(core.reply_traces(**self.coords), [])

            # An eligible Stop must wait for evidence beyond the last unconfirmed response.
            self._write_rows(self.transcript_full, user(0), reply(1, "final answer"), reply(2, "confirmed"))
            intent.receive(
                self._payload("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=False),
                self.project,
            )
            traces = core.reply_traces(**self.coords)
            self.assertEqual(len(traces), 1)
            self.assertEqual(traces[0]["text"], "confirmed")

    def test_session_start_deduplicates_delivered_receipt(self):
        from platforms.antigravity import intent

        payload = self._payload("SessionStart")
        out1 = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", out1):
            intent.main()
        self.assertIn("injectSteps", json.loads(out1.getvalue()))

        out2 = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", out2):
            intent.main()
        self.assertEqual(json.loads(out2.getvalue()), {})

    def test_unresolved_stop_blocks_next_preinvocation_and_only_same_turn_eligible_stop_resolves(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        cases = (
            ("continuationActive", dict(terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=True)),
            ("MAX_INVOCATIONS", dict(terminationReason="MAX_INVOCATIONS", fullyIdle=True, continuationActive=False)),
            ("missing_terminationReason", dict(fullyIdle=True, continuationActive=False)),
        )
        for label, stop_overrides in cases:
            with self.subTest(case=label):
                sid = str(uuid.uuid4())
                logs = self.home / ".gemini" / "antigravity" / "brain" / sid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                transcript = logs / "transcript_full.jsonl"
                coords = dict(root=self.ledger, platform="antigravity", session_id=sid)

                self._write_rows(transcript, user(0))
                with mock.patch.object(os, "environ", self.base_env):
                    intent.receive(
                        self._payload("PreInvocation", conversationId=sid, rootConversationId=sid, transcript=transcript),
                        self.project,
                    )
                    self._write_rows(transcript, user(0), reply(1, f"intermediate reply ({label})"))
                    stop_payload = self._payload(
                        "Stop",
                        conversationId=sid,
                        rootConversationId=sid,
                        transcript=transcript,
                        **stop_overrides,
                    )
                    if label == "missing_terminationReason":
                        stop_payload.pop("terminationReason", None)
                    intent.receive(stop_payload, self.project)
                    self.assertEqual(core.reply_traces(**coords), [])
                    self.assertEqual(intent.read_turn_dispositions(self.ledger, sid)[0]["disposition"], "UNRESOLVED")

                    # Next user turn arrives: PreInvocation MUST NOT auto-finalize UNRESOLVED turn 0!
                    self._write_rows(transcript, user(0), reply(1, f"intermediate reply ({label})"), user(2))
                    intent.receive(
                        self._payload(
                            "PreInvocation",
                            conversationId=sid,
                            rootConversationId=sid,
                            transcript=transcript,
                            invocationNum=0,
                            initialNumSteps=3,
                        ),
                        self.project,
                    )
                    self.assertEqual(core.reply_traces(**coords), [])
                    audit_rows = self._audit_rows(sid)
                    self.assertTrue(
                        any(r.get("status") == "skipped_unresolved_turn_recovery" for r in audit_rows),
                        audit_rows,
                    )

                    # Eligible final Stop for turn 2 MUST record ONLY turn 2, never resolving turn 0!
                    self._write_rows(
                        transcript,
                        user(0),
                        reply(1, f"intermediate reply ({label})"),
                        user(2),
                        reply(3, f"final turn 2 ({label})"),
                    )
                    intent.receive(
                        self._payload("Stop", conversationId=sid, rootConversationId=sid, transcript=transcript),
                        self.project,
                    )
                    traces = core.reply_traces(**coords)
                    self.assertEqual([(t["turn_id"], t["text"]) for t in traces], [("2", f"final turn 2 ({label})")])
                    disps = intent.read_turn_dispositions(self.ledger, sid)
                    self.assertEqual(disps[0]["disposition"], "UNRESOLVED")
                    self.assertEqual(disps[2]["disposition"], "RESOLVED")

        # Subsequent eligible final Stop for the SAME turn 0 resolves UNRESOLVED -> RESOLVED,
        # whereas terminal CANCELED stays immutable even if an eligible Stop arrives later.
        sid_same = str(uuid.uuid4())
        logs_same = self.home / ".gemini" / "antigravity" / "brain" / sid_same / ".system_generated" / "logs"
        logs_same.mkdir(parents=True)
        transcript_same = logs_same / "transcript_full.jsonl"
        coords_same = dict(root=self.ledger, platform="antigravity", session_id=sid_same)
        self._write_rows(transcript_same, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(
                self._payload("PreInvocation", conversationId=sid_same, rootConversationId=sid_same, transcript=transcript_same),
                self.project,
            )
            self._write_rows(transcript_same, user(0), reply(1, "partial before limit"))
            intent.receive(
                self._payload(
                    "Stop",
                    conversationId=sid_same,
                    rootConversationId=sid_same,
                    transcript=transcript_same,
                    terminationReason="MAX_INVOCATIONS",
                    fullyIdle=True,
                    continuationActive=False,
                ),
                self.project,
            )
            self.assertEqual(intent.read_turn_dispositions(self.ledger, sid_same)[0]["disposition"], "UNRESOLVED")
            self._write_rows(transcript_same, user(0), reply(1, "partial before limit"), reply(2, "final resolved answer"))
            intent.receive(
                self._payload(
                    "Stop",
                    conversationId=sid_same,
                    rootConversationId=sid_same,
                    transcript=transcript_same,
                    terminationReason="NO_TOOL_CALL",
                    fullyIdle=True,
                    continuationActive=False,
                ),
                self.project,
            )
            self.assertEqual(
                [(t["turn_id"], t["text"]) for t in core.reply_traces(**coords_same)],
                [("0", "final resolved answer")],
            )
            self.assertEqual(intent.read_turn_dispositions(self.ledger, sid_same)[0]["disposition"], "RESOLVED")

        sid_cancel = str(uuid.uuid4())
        logs_cancel = self.home / ".gemini" / "antigravity" / "brain" / sid_cancel / ".system_generated" / "logs"
        logs_cancel.mkdir(parents=True)
        transcript_cancel = logs_cancel / "transcript_full.jsonl"
        coords_cancel = dict(root=self.ledger, platform="antigravity", session_id=sid_cancel)
        self._write_rows(transcript_cancel, user(0))
        with mock.patch.object(os, "environ", self.base_env):
            intent.receive(
                self._payload("PreInvocation", conversationId=sid_cancel, rootConversationId=sid_cancel, transcript=transcript_cancel),
                self.project,
            )
            self._write_rows(transcript_cancel, user(0), reply(1, "canceled partial"))
            intent.receive(
                self._payload(
                    "Stop",
                    conversationId=sid_cancel,
                    rootConversationId=sid_cancel,
                    transcript=transcript_cancel,
                    terminationReason="USER_CANCELED",
                    fullyIdle=True,
                    continuationActive=False,
                ),
                self.project,
            )
            self.assertEqual(intent.read_turn_dispositions(self.ledger, sid_cancel)[0]["disposition"], "CANCELED")
            # A later eligible Stop MUST NOT override terminal CANCELED.
            intent.receive(
                self._payload(
                    "Stop",
                    conversationId=sid_cancel,
                    rootConversationId=sid_cancel,
                    transcript=transcript_cancel,
                    terminationReason="NO_TOOL_CALL",
                    fullyIdle=True,
                    continuationActive=False,
                ),
                self.project,
            )
            self.assertEqual(core.reply_traces(**coords_cancel), [])
            self.assertEqual(intent.read_turn_dispositions(self.ledger, sid_cancel)[0]["disposition"], "CANCELED")

    def test_crash_after_record_turn_before_pending_write_recovers_same_input_id(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        self._write_rows(self.transcript_full, user(0))
        payload = self._payload("PreInvocation", invocationNum=0, initialNumSteps=1)

        # Simulate process crash immediately after record_turn commits, BEFORE _record_receipt_state writes `pending`.
        crash_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", crash_out), \
             mock.patch.object(intent, "_record_receipt_state", side_effect=RuntimeError("crash before pending")):
            intent.main()

        # Input was committed, but session-checks.sqlite3 has NO pending record yet (prior_state is None).
        self.assertEqual(json.loads(crash_out.getvalue()), {})
        events_after_crash = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(events_after_crash), 1)
        original_id = events_after_crash[0]["input_event_id"]
        self.assertIsNone(intent.read_receipt_delivery_state(self.ledger, self.sid, original_id))

        # Same-turn PreInvocation retry MUST recover and emit the SAME input_event_id without duplicate turn, then mark emitted.
        retry_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", retry_out):
            intent.main()

        parsed = json.loads(retry_out.getvalue())
        self.assertIn("injectSteps", parsed)
        self.assertIn(original_id, parsed["injectSteps"][0]["systemMessage"]["systemMessage"])
        events_after_retry = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual(len(events_after_retry), 1)
        self.assertEqual(intent.read_receipt_delivery_state(self.ledger, self.sid, original_id)["state"], "emitted")

        # Subsequent retry after emitted must remain inert.
        third_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", third_out):
            intent.main()
        self.assertEqual(json.loads(third_out.getvalue()), {})

        # Lookup failure (corrupt session-checks.sqlite3) must be distinguished from absence and fail closed.
        (self.ledger / "session-checks.sqlite3").write_bytes(b"not a valid sqlite database")
        corrupt_out = io.StringIO()
        with mock.patch.object(os, "environ", self.base_env), \
             mock.patch.object(sys, "argv", [str(ROOT / "platforms/antigravity/intent.py"), "--global"]), \
             mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))), \
             mock.patch.object(sys, "stdout", corrupt_out):
            intent.main()
        self.assertEqual(json.loads(corrupt_out.getvalue()), {})
        audit_rows = self._audit_rows()
        self.assertTrue(any(r.get("status") == "receipt_state_lookup_failed" for r in audit_rows), audit_rows)

    def test_wait_budget_handles_transcript_creation_lag_and_stop_final_reply_flush_lag(self):
        import ledger_access
        from platforms.antigravity import intent

        core = ledger_access.load_ledger()
        env_wait = dict(self.base_env, GHOST_ALICE_TRANSCRIPT_WAIT_MS="300")

        # (1) Designated transcript file does NOT exist at PreInvocation start; created 50ms later.
        self.assertFalse(self.transcript_full.exists())

        def delayed_create():
            time.sleep(0.05)
            self._write_rows(self.transcript_full, user(0))

        creator = threading.Thread(target=delayed_create, daemon=True)
        creator.start()
        try:
            with mock.patch.object(os, "environ", env_wait):
                receipt = intent.receive(self._payload("PreInvocation"), self.project)
        finally:
            creator.join(timeout=2)
        self.assertIn("session-intent-observation-receipt.v2", receipt)
        observed = [e for e in core.read_session_events(**self.coords) if e["event"] == "input-observed"]
        self.assertEqual([e["link_key"] for e in observed], ["antigravity:user:0"])

        # (2) Stop fires while transcript only has USER_INPUT(0); final PLANNER_RESPONSE(1) flushes 50ms later.
        def delayed_reply_flush():
            time.sleep(0.05)
            self._write_rows(self.transcript_full, user(0), reply(1, "delayed final stop reply"))

        flusher = threading.Thread(target=delayed_reply_flush, daemon=True)
        flusher.start()
        try:
            with mock.patch.object(os, "environ", env_wait):
                intent.receive(self._payload("Stop"), self.project)
        finally:
            flusher.join(timeout=2)
        traces = core.reply_traces(**self.coords)
        self.assertEqual([(t["turn_id"], t["text"]) for t in traces], [("0", "delayed final stop reply")])


class StaticOwnedFileGuardTests(unittest.TestCase):
    OWNED_PYTHON_FILES = (
        ROOT / "platforms/antigravity/plugin.py",
        ROOT / "platforms/antigravity/project.py",
        ROOT / "platforms/antigravity/intent.py",
        Path(__file__).resolve(),
    )

    def _imported_roots(self, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.split(".")[0])
        return found

    def test_zero_re_imports_across_owned_files(self):
        for path in self.OWNED_PYTHON_FILES:
            with self.subTest(path=str(path)):
                self.assertTrue(path.is_file(), f"Missing owned file: {path}")
                self.assertNotIn("re", self._imported_roots(path))

    def test_no_installer_module_imports_in_antigravity_modules(self):
        for path in self.OWNED_PYTHON_FILES[:3]:
            with self.subTest(path=str(path)):
                self.assertEqual(self._imported_roots(path) & INSTALLER_MODULES, set())

    def test_antigravity_agents_md_has_no_core_paraphrasing(self):
        text = (ROOT / "platforms/antigravity/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(".agents/ghost-alice/common-governance.md", text)
        self.assertNotIn("Confirm the current input against the ledger", text)
        self.assertNotIn("If the input is absent or mismatched, leave it unwritten", text)


if __name__ == "__main__":
    unittest.main()

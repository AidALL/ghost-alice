"""Test host selection, project commands, process identification and ledger migration across four hosts."""
from __future__ import annotations

import ast
import base64
import contextlib
from contextlib import closing
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import content_digest  # noqa: E402
import global_rule_blocks  # noqa: E402
import hook_definitions  # noqa: E402
import install_destination  # noqa: E402
import install_hooks  # noqa: E402
import install_lock  # noqa: E402
import install_transaction  # noqa: E402
import installed_payload  # noqa: E402
import ledger_access  # noqa: E402
import runtime_config  # noqa: E402
from installer import (  # noqa: E402
    adapter_install,
    aside_participant,
    cli,
    diagnostics,
    gateway_participant,
    hosts,
    locations,
    participants,
    record_move,
    report,
    runner,
    transaction,
)
from installer.runner import ToolResult  # noqa: E402
from symlink_testing import fixture_symlink  # noqa: E402
from installer_testing import (  # noqa: E402
    destination_fixture,
    installer_env,
    installer_observations,
    make_source,
    quiet,
    use_source,
)

SHARED = Path(__file__).resolve().parent
REPO_ROOT = SHARED.parent


class FourHostLocationTests(unittest.TestCase):
    def test_six_responsibility_sets_are_separated_with_backward_compat(self):
        self.assertEqual(locations.ALL_HOSTS, ("claude", "codex", "antigravity", "aside"))
        self.assertEqual(locations.NATIVE_HOOK_PLATFORMS, ("claude", "codex"))
        self.assertEqual(locations.PLATFORMS, ("claude", "codex"))
        self.assertEqual(locations.PROJECT_ADAPTER_PLATFORMS, ("antigravity", "aside"))
        self.assertEqual(locations.PROCESS_OBSERVATION_HOSTS, ("claude", "codex", "antigravity", "aside"))
        self.assertEqual(locations.LEDGER_BINDING_PROVIDERS, ("claude", "codex", "antigravity", "aside"))
        self.assertEqual(locations.MANAGED_SERVICE_PARTICIPANTS, ("gateway", "aside"))

    def test_four_host_path_helpers_and_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            self.assertEqual(locations.antigravity_config_dir(home), home / ".gemini" / "config")
            self.assertEqual(
                locations.antigravity_plugin_dir(home),
                home / ".gemini" / "config" / "plugins" / "ghost-alice",
            )
            self.assertEqual(locations.aside_root(home), home / ".aside")
            # Empty home -> nothing detected
            self.assertEqual(locations.detect_all_present_hosts(home), [])
            # .gemini/config alone without an antigravity dir does not detect antigravity
            (home / ".gemini" / "config").mkdir(parents=True)
            # Invalid Aside profile ID ("00", "other") does not detect aside
            (home / ".aside" / "u" / "00").mkdir(parents=True)
            (home / ".aside" / "u" / "other").mkdir(parents=True)
            self.assertEqual(locations.detect_all_present_hosts(home), [])
            # Valid 4 hosts detected in canonical order
            (home / ".aside" / "u" / "0").mkdir(parents=True)
            (home / ".gemini" / "antigravity").mkdir(parents=True)
            (home / ".codex").mkdir()
            (home / ".claude").mkdir()
            self.assertEqual(
                locations.detect_all_present_hosts(home),
                ["claude", "codex", "antigravity", "aside"],
            )

    def test_windows_home_prioritizes_userprofile_and_known_folder_over_git_bash_home(self):
        # Git Bash sets HOME=/c/Users/alice while USERPROFILE=C:\Users\alice
        env_git_bash = {"HOME": "/c/Users/alice", "USERPROFILE": r"C:\Users\alice"}
        self.assertEqual(
            locations.home(env=env_git_bash, os_name="nt"),
            Path(r"C:\Users\alice"),
        )
        # Consistent Windows USERPROFILE and HOME
        env_consistent = {"HOME": r"C:\Users\alice", "USERPROFILE": r"C:\Users\alice"}
        self.assertEqual(
            locations.home(env=env_consistent, os_name="nt"),
            Path(r"C:\Users\alice"),
        )
        # Missing USERPROFILE falls back to Known Folder before Git Bash HOME
        env_no_up = {"HOME": "/c/Users/alice"}
        self.assertEqual(
            locations.home(env=env_no_up, os_name="nt", known_folder_fn=lambda: r"C:\Users\known"),
            Path(r"C:\Users\known"),
        )


class HostsZeroRegexMacAndWindowsTests(unittest.TestCase):
    def setUp(self):
        if not hasattr(os, "getuid"):
            self.enterContext(mock.patch.object(os, "getuid", create=True, return_value=1000))

    def test_hosts_module_contains_zero_re_imports(self):
        # Avoid import re and all hand-written regexes from hosts.py
        tree = ast.parse((SHARED / "installer" / "hosts.py").read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module.split(".")[0])
        self.assertNotIn("re", imported)

    def test_macos_bundle_map_has_no_none_hosts_and_covers_all_four_codex_bundles(self):
        self.assertNotIn(None, hosts.MACOS_DESKTOP_BUNDLES.values())
        expected = {
            "com.openai.codex": "codex",
            "com.openai.codex.cli": "codex",
            "com.openai.sky.app": "codex",
            "com.openai.sky.CUAService": "codex",
            "com.anthropic.claudefordesktop": "claude",
            "com.google.antigravity": "antigravity",
            "at.studio.AsideBrowser": "aside",
        }
        for bundle_id, expected_host in expected.items():
            self.assertEqual(hosts.MACOS_DESKTOP_BUNDLES.get(bundle_id), expected_host, bundle_id)
        self.assertNotIn("com.anthropic.claude-code-url-handler", hosts.MACOS_DESKTOP_BUNDLES)

    def test_macos_spot_symlink_and_claude_url_handler_distinctness(self):
        for alias in (None, "Spot"):
            with self.subTest(spot_symlink=alias):
                self.check_macos_bundles(alias)

    def check_macos_bundles(self, alias):
        # 4 Codex bundles + Spot.app/Contents/MacOS/Spot -> ChatGPT Dot symlink
        # + Claude Code URL Handler.app NEVER classified as Claude Code CLI!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def make_bundle(app_name: str, bundle_id: str, cf_exec: str, *, symlink_name: str | None = None) -> str:
                contents = root / app_name / "Contents"
                macos = contents / "MacOS"
                macos.mkdir(parents=True)
                (contents / "Info.plist").write_bytes(
                    plistlib.dumps({"CFBundleIdentifier": bundle_id, "CFBundleExecutable": cf_exec})
                )
                target = macos / cf_exec
                target.write_bytes(b"")
                if symlink_name is not None:
                    link = macos / symlink_name
                    fixture_symlink(link, cf_exec)
                    return link.as_posix()
                return target.as_posix()

            chatgpt = make_bundle("ChatGPT.app", "com.openai.codex", "ChatGPT")
            codex_cli = make_bundle("CodexCLI.app", "com.openai.codex.cli", "codex")
            spot = make_bundle("Spot.app", "com.openai.sky.app", "ChatGPT Dot", symlink_name=alias)
            cua = make_bundle("Codex Computer Use.app", "com.openai.sky.CUAService", "CUAService")
            url_handler = make_bundle(
                "Claude Code URL Handler.app", "com.anthropic.claude-code-url-handler", "claude"
            )
            ag = make_bundle("Antigravity.app", "com.google.antigravity", "Antigravity")
            aside = make_bundle("Aside.app", "at.studio.AsideBrowser", "Aside")

            rows = (
                f"10 1 {chatgpt}\n"
                f"11 10 {codex_cli}\n"
                f"12 10 {spot}\n"
                f"13 10 {cua}\n"
                f"14 1 {url_handler}\n"
                f"15 1 {ag}\n"
                f"16 1 {aside}\n"
            )
            with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)):
                seen = hosts.observe_writers(["claude", "codex", "antigravity", "aside"], platform="darwin")

            self.assertEqual(seen["codex"].state, "running")
            self.assertEqual(seen["codex"].pids, (10, 11, 12, 13))
            self.assertEqual(seen["claude"].state, "absent")
            self.assertEqual(seen["claude"].pids, ())
            self.assertEqual(seen["antigravity"].state, "running")
            self.assertEqual(seen["antigravity"].pids, (15,))
            self.assertEqual(seen["aside"].state, "running")
            self.assertEqual(seen["aside"].pids, (16,))

    def test_direct_parse_hook_runner_argv_and_four_host_python_attribution(self):
        # Pass argv directly to parse_hook_runner_argv without shlex.join round-trip
        gate = "/tmp/dir with 'spaces'/hook_profile_gate.py"
        payload = base64.urlsafe_b64encode(b"{}").decode("ascii")
        v2_argv = ["/opt/homebrew/bin/python3", "-I", "-B", "-X", "utf8", gate, "run", "session-intent", "codex", payload]
        ag_argv = ["/opt/homebrew/bin/python3", "-I", "-B", "-X", "utf8", str(REPO_ROOT / "platforms/antigravity/intent.py"), "--global"]
        aside_argv = ["/opt/homebrew/bin/python3", "-I", "-B", "-X", "utf8", str(REPO_ROOT / "platforms/aside/sync.py"), "--profile", "0", "--watch-profile"]
        rows = "20 1 /opt/homebrew/bin/python3\n21 1 /opt/homebrew/bin/python3\n22 1 /opt/homebrew/bin/python3\n"
        argv_map = {20: v2_argv, 21: ag_argv, 22: aside_argv}

        with mock.patch.object(hosts.runner, "run_command", return_value=ToolResult(0, rows)), \
                mock.patch.object(hosts, "_process_argv", side_effect=lambda pid, plat: argv_map[pid]), \
                mock.patch.object(
                    hook_definitions,
                    "parse_hook_runner_argv",
                    wraps=hook_definitions.parse_hook_runner_argv,
                ) as parse_argv_spy, \
                mock.patch.object(
                    hook_definitions,
                    "parse_hook_runner_command",
                    side_effect=AssertionError("hosts.py must not round-trip argv through parse_hook_runner_command"),
                ):
            seen = hosts.observe_writers(["claude", "codex", "antigravity", "aside"], platform="darwin")

        self.assertGreaterEqual(parse_argv_spy.call_count, 1)
        self.assertEqual(parse_argv_spy.call_args_list[0].args[0], v2_argv)
        self.assertEqual(seen["codex"].pids, (20,))
        self.assertEqual(seen["antigravity"].pids, (21,))
        self.assertEqual(seen["aside"].pids, (22,))
        self.assertEqual(seen["claude"].state, "absent")

    def test_windows_two_stage_classification_and_action_verification(self):
        # Stage 1: candidate identity separation
        claude_desktop_row = {
            "ProcessId": 100,
            "ParentProcessId": 1,
            "Name": "Claude.exe",
            "ExecutablePath": r"C:\Users\u\AppData\Local\AnthropicClaude\Claude.exe",
            "ProductName": "Claude",
            "MainWindowHandle": 500,
            "StartTime": 1000,
            "SessionId": 1,
        }
        claude_code_row = {
            "ProcessId": 101,
            "ParentProcessId": 1,
            "Name": "claude.exe",
            "ExecutablePath": r"C:\Users\u\.local\bin\claude.exe",
            "ProductName": "Claude Code",
            "MainWindowHandle": 0,
            "StartTime": 1001,
            "SessionId": 1,
        }
        ag_row = {
            "ProcessId": 102,
            "ParentProcessId": 1,
            "Name": "Antigravity.exe",
            "ExecutablePath": r"C:\Users\u\AppData\Local\Programs\antigravity\Antigravity.exe",
            "ProductName": "Antigravity",
            "MainWindowHandle": 502,
            "StartTime": 1002,
            "SessionId": 1,
        }
        aside_row = {
            "ProcessId": 103,
            "ParentProcessId": 1,
            "Name": "Aside.exe",
            "ExecutablePath": r"C:\Program Files\Aside\Application\Aside.exe",
            "ProductName": "Aside",
            "MainWindowHandle": 503,
            "StartTime": 1003,
            "SessionId": 1,
        }
        aside_daemon_row = {
            "ProcessId": 104,
            "ParentProcessId": 103,
            "Name": "aside-daemon.exe",
            "ExecutablePath": r"C:\Program Files\Aside\Application\aside-daemon.exe",
            "ProductName": "Aside",
            "MainWindowHandle": 0,
            "StartTime": 1004,
            "SessionId": 1,
        }
        aside_memory_row = {
            "ProcessId": 105,
            "ParentProcessId": 104,
            "Name": "aside-memory-engine.exe",
            "ExecutablePath": r"C:\Program Files\Aside\Application\aside-memory-engine.exe",
            "ProductName": None,
            "MainWindowHandle": 0,
            "StartTime": 1005,
            "SessionId": 1,
        }
        codex_cua_row = {
            "ProcessId": 106,
            "ParentProcessId": 1,
            "Name": "codex-computer-use.exe",
            "ExecutablePath": r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1\app\codex-computer-use.exe",
            "CodexRoot": r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1",
            "ProductName": "Codex",
            "MainWindowHandle": 506,
            "StartTime": 1006,
            "SessionId": 1,
        }

        c_desktop = hosts.classify_windows_process_candidate(claude_desktop_row)
        c_code = hosts.classify_windows_process_candidate(claude_code_row)
        c_ag = hosts.classify_windows_process_candidate(ag_row)
        c_aside = hosts.classify_windows_process_candidate(aside_row)
        c_daemon = hosts.classify_windows_process_candidate(aside_daemon_row)
        c_mem = hosts.classify_windows_process_candidate(aside_memory_row)
        c_cua = hosts.classify_windows_process_candidate(codex_cua_row)

        self.assertEqual((c_desktop.host, c_desktop.role), ("claude", "desktop"))
        self.assertEqual((c_code.host, c_code.role), ("claude", "cli"))
        self.assertEqual((c_ag.host, c_ag.role), ("antigravity", "desktop"))
        self.assertEqual((c_aside.host, c_aside.role), ("aside", "desktop"))
        self.assertEqual((c_daemon.host, c_daemon.role), ("aside", "daemon"))
        self.assertEqual((c_mem.host, c_mem.role), ("aside", "unknown"))
        self.assertEqual((c_cua.host, c_cua.role), ("codex", "desktop"))

        # Stage 2: action verification enforces SessionId, parent start-order, resource intersection, and never targets unknown helpers
        d_desktop = hosts.verify_windows_process_for_action(
            c_desktop, claude_desktop_row, expected_session_id=1, affected_hosts=frozenset({"claude"})
        )
        self.assertEqual(d_desktop.action, "desktop_close")
        self.assertIsNotNone(d_desktop.desktop_app)

        d_code = hosts.verify_windows_process_for_action(
            c_code, claude_code_row, expected_session_id=1, affected_hosts=frozenset({"claude"})
        )
        self.assertEqual(d_code.action, "force_backend")

        # Unverified helper stays unknown and is NOT targeted for shutdown
        d_mem = hosts.verify_windows_process_for_action(
            c_mem, aside_memory_row, expected_session_id=1, affected_hosts=frozenset({"aside"})
        )
        self.assertEqual(d_mem.action, "unknown")
        self.assertIsNone(d_mem.desktop_app)

        # Wrong SessionId blocks targeting
        d_wrong_session = hosts.verify_windows_process_for_action(
            c_ag, ag_row, expected_session_id=2, affected_hosts=frozenset({"antigravity"})
        )
        self.assertEqual(d_wrong_session.action, "unknown")

        # Parent start-order inversion (possible PID reuse) blocks auto termination
        d_pid_reuse = hosts.verify_windows_process_for_action(
            c_code, claude_code_row, expected_session_id=1, parent_started=2000, affected_hosts=frozenset({"claude"})
        )
        self.assertEqual(d_pid_reuse.action, "manual")

        # Outside affected shutdown scope -> skip
        d_outside = hosts.verify_windows_process_for_action(
            c_ag, ag_row, expected_session_id=1, affected_hosts=frozenset({"claude"})
        )
        self.assertEqual(d_outside.action, "skip")

    def test_resource_based_shutdown_scope(self):
        self.assertEqual(
            hosts.affected_shutdown_hosts(["antigravity"]),
            frozenset({"antigravity"}),
        )
        self.assertEqual(
            hosts.affected_shutdown_hosts(["claude"], active_journal_hosts=["codex"], ledger_move_hosts=["aside"]),
            frozenset({"claude", "codex", "aside"}),
        )
        # 'adapters' journal expands to project adapter hosts, 'installer' ignored
        self.assertEqual(
            hosts.affected_shutdown_hosts([], active_journal_hosts=["adapters", "installer"]),
            frozenset({"antigravity", "aside"}),
        )


class GlobalRuleBlocksRequireCommonTests(unittest.TestCase):
    def test_require_common_enforces_single_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = root / "platforms" / "common-governance.md"
            common.parent.mkdir(parents=True)
            common.write_text("# Common\nShared body.\n", encoding="utf-8")

            missing = root / "platforms" / "claude" / "CLAUDE.md"
            missing.parent.mkdir(parents=True)
            missing.write_text("# Ghost-ALICE Claude Bootstrap\nNo placeholder.\n", encoding="utf-8")

            # Backward-compatible default (require_common=False) allows templates without placeholder
            self.assertIn("No placeholder.", global_rule_blocks.platform_contract_text(missing))
            # Strict mode requires {{COMMON_GOVERNANCE}}
            with self.assertRaises(global_rule_blocks.GlobalRuleBlockError):
                global_rule_blocks.platform_contract_text(missing, require_common=True)

            valid = root / "platforms" / "codex" / "AGENTS.md"
            valid.parent.mkdir(parents=True)
            valid.write_text("# Ghost-ALICE Codex Bootstrap\n{{COMMON_GOVERNANCE}}\nHost tail.\n", encoding="utf-8")
            rendered = global_rule_blocks.platform_contract_text(valid, require_common=True)
            self.assertIn("Shared body.", rendered)
            self.assertNotIn("{{COMMON_GOVERNANCE}}", rendered)

            duplicate = root / "platforms" / "codex" / "DUP.md"
            duplicate.write_text("{{COMMON_GOVERNANCE}}\n{{COMMON_GOVERNANCE}}\n", encoding="utf-8")
            with self.assertRaises(global_rule_blocks.GlobalRuleBlockError):
                global_rule_blocks.platform_contract_text(duplicate, require_common=True)


class FourHostCliAndDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.source = make_source(root / "src")
        self.enterContext(use_source(self.source))
        self.env = mock.patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                   XDG_CONFIG_HOME=str(self.home / ".config"),
                                   GHOST_ALICE_INSTALL_LOCALE="en")
        self.env.start()
        self.addCleanup(self.env.stop)
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GHOST_ALICE_RUNTIME_SHARED_DIR", "GHOST_ALICE_GHOST_ROOT"):
            os.environ.pop(key, None)
        quiet(self.home)

    @staticmethod
    def captured(fn, *args, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = fn(*args, **kwargs)
        return result, out.getvalue() + err.getvalue()

    def test_no_implicit_claude_default_and_all_four_platforms_accepted(self):
        self.assertIsNone(cli.Options().platform)
        for host in ("claude", "codex", "antigravity", "aside"):
            opts = cli.parse_options(["--platform", host, "--status"])
            self.assertEqual(opts.platform, host)
            self.assertTrue(opts.platform_explicit)

    def test_prompt_platform_lists_and_accepts_all_four_hosts(self):
        from installer import terminal

        for reply, expected in (("1", "claude"), ("2", "codex"), ("3", "antigravity"), ("4", "aside"), ("antigravity", "antigravity"), ("aside", "aside")):
            with self.subTest(reply=reply), \
                    mock.patch.object(sys.stdin, "isatty", return_value=True), \
                    mock.patch.object(terminal, "_discard_previous_input"), \
                    mock.patch("builtins.input", side_effect=[reply, "q"]):
                try:
                    selected, out = self.captured(cli.prompt_platform)
                except cli.InstallerExit:
                    self.fail(f"prompt_platform rejected {reply!r}")
                self.assertEqual(selected, expected)
                self.assertIn("Antigravity", out)
                self.assertIn("Aside", out)

    def test_project_cli_delegates_to_adapter_install_run_project(self):
        project = self.home / "demo-project"
        project.mkdir()
        with mock.patch.object(adapter_install, "run_project") as run_proj:
            rc, out = self.captured(
                cli.main,
                ["project", "install", "antigravity", "aside", "--project", str(project), "--intent", "--no-observe"],
            )
        self.assertEqual(rc, 0, out)
        run_proj.assert_called_once_with(
            project.resolve(),
            "install",
            {"antigravity", "aside"},
            False,
            True,
        )
        # Status action runs without creating lock or requiring --observe
        with mock.patch.object(adapter_install, "run_project") as run_proj:
            rc, out = self.captured(cli.main, ["project", "status", "antigravity", "--project", str(project)])
        self.assertEqual(rc, 0, out)
        run_proj.assert_called_once_with(project.resolve(), "status", {"antigravity"}, None, None)

        # --observe on non-antigravity host is rejected cleanly
        rc, out = self.captured(cli.main, ["project", "install", "aside", "--project", str(project), "--observe"])
        self.assertNotEqual(rc, 0)

    def test_global_antigravity_and_aside_status_and_doctor_without_claude_or_codex(self):
        # Neither ~/.claude nor ~/.codex exists!
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        (self.home / ".aside" / "u" / "0").mkdir(parents=True)
        config_json = self.home / ".gemini" / "config" / "config.json"
        config_json.parent.mkdir(parents=True, exist_ok=True)
        original_config = b'{"plugins": {"other-plugin": {"enabled": true}}}\n'
        config_json.write_bytes(original_config)

        # Install real user adapters using repo checkout so plugin 1A & Aside files exist
        with use_source(REPO_ROOT), mock.patch.object(locations, "home", return_value=self.home):
            adapter_install.sync("install", start=False, home=self.home)
            if sys.platform == "linux":
                self.assertTrue((self.home / ".config/autostart/ghost-alice-aside-0.desktop").is_file())

            rc_ag_status, out_ag_status = self.captured(cli.main, ["--platform", "antigravity", "--status"])
            self.assertEqual(rc_ag_status, 0, out_ag_status)
            self.assertIn("antigravity", out_ag_status.lower())
            self.assertIn("host_adopted", out_ag_status)
            self.assertIn("recording_verified", out_ag_status)

            rc_ag_doctor, out_ag_doctor = self.captured(cli.main, ["--platform", "antigravity", "--doctor"])
            self.assertEqual(rc_ag_doctor, 0, out_ag_doctor)
            # Antigravity config.json MUST NOT be mutated!
            self.assertEqual(config_json.read_bytes(), original_config)

            rc_aside_status, out_aside_status = self.captured(cli.main, ["--platform", "aside", "--status"])
            self.assertEqual(rc_aside_status, 0, out_aside_status)
            self.assertIn("aside", out_aside_status.lower())

            # Structured 5-state summary reports independent states and never fabricates host_adopted
            summary_all = diagnostics.inspect_all_hosts(self.home, check_agy=False)
            self.assertEqual(set(summary_all.keys()), {"claude", "codex", "antigravity", "aside"})
            self.assertEqual(summary_all["antigravity"]["installed"], "verified")
            self.assertEqual(summary_all["antigravity"]["host_adopted"], "unknown")
            self.assertEqual(summary_all["antigravity"]["recording_verified"], "unknown")
            self.assertEqual(summary_all["aside"]["installed"], "verified")
            self.assertEqual(summary_all["aside"]["host_adopted"], "unknown")
            self.assertEqual(summary_all["aside"]["recording_verified"], "unknown")

            # Symmetric --repair and --uninstall for antigravity/aside without claude/codex
            with mock.patch.object(adapter_install, "sync") as sync_mock:
                rc_rep, out_rep = self.captured(cli.main, ["--platform", "antigravity", "--repair"])
                self.assertEqual(rc_rep, 0, out_rep)
                sync_mock.assert_called_once_with("repair", start=True, target_hosts=("antigravity",))

            with mock.patch.object(cli.adapters, "uninstall", return_value=0) as uninst_mock:
                rc_un, out_un = self.captured(cli.main, ["--platform", "aside", "--uninstall"])
                self.assertEqual(rc_un, 0, out_un)
                uninst_mock.assert_called_once_with(target_hosts=("aside",))


class FakeAsideWatcherEffects:
    """In-memory AsideWatcherEffects tracking staged barrier transitions."""

    def __init__(self, *, running: bool = True):
        self.running = running
        self.events: list[tuple[str, str]] = []
        self.barrier_seen_at_start_ready: list[dict | None] = []

    def observe_running(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        return self.running

    def active_lifetime(self, lifetime_file: Path, token: str) -> bool:
        return self.running

    def stop(self, profile: str, lifetime_file: Path, token: str, script: Path) -> bool:
        self.events.append(("stop", profile))
        self.running = False
        return True

    def write_lifetime(self, lifetime_file: Path, token: str) -> None:
        lifetime_file.parent.mkdir(parents=True, exist_ok=True)
        lifetime_file.write_text(token, encoding="utf-8")

    def start(self, home: Path, profile: str, token: str, script: Path, lifetime_file: Path, python_executable: str | None = None) -> int:
        self.events.append(("start", profile))
        self.running = True
        self.barrier_seen_at_start_ready.append(ledger_access.read_migration_barrier(home / ".ghost-alice", strict=False))
        return 4242

    def confirm_ready(self, home: Path, profile: str, pid: int, script: Path, lifetime_file: Path, token: str) -> bool:
        self.events.append(("ready", profile))
        return True

    def enable_writes(self, ghost_root: Path, profile: str, lifetime_file: Path, token: str) -> None:
        barrier = ledger_access.read_migration_barrier(ghost_root, strict=True)
        if barrier is not None:
            raise aside_participant.AsideServiceError(
                f"Barrier still active: {barrier['generation']}", phase="write-enable"
            )
        self.events.append(("enable_writes", profile))


class FourHostNineStepMigrationAndCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.ghost = self.home / ".ghost-alice"
        self.ghost.mkdir(parents=True)
        self.a = self.home / "checkout" / "session-intent"
        self.b = self.ghost / "session-intent"
        self.a.mkdir(parents=True)
        self.env = installer_env(self.home)
        self.enterContext(mock.patch.dict(os.environ, self.env, clear=True))
        self.enterContext(installer_observations())
        self.ledger = ledger_access.load_ledger()
        self.ledger.record_turn(root=self.a, platform="claude", session_id="s1", raw_input="initial turn")
        self.before = self.ledger.read_session_state(root=self.a, platform="claude", session_id="s1")

        # Install Claude hooks pointing to self.a
        self.claude_dir = self.home / ".claude"
        self.claude_dir.mkdir(parents=True)
        self.shared_dir = self.ghost / "runtime" / "current" / "_shared"
        self.shared_dir.mkdir(parents=True)
        dest = destination_fixture(self.home)
        dest.update(
            ghost_root=str(self.ghost),
            platform_dir=str(self.claude_dir),
            ledger_root=str(self.a),
            runtime_shared_dir=str(self.shared_dir),
        )
        install_hooks.install_hook("claude", destination=dest)
        # Also bind antigravity and aside in config.json to self.a to test 4-host retargeting!
        cfg = runtime_config.load_config(strict=True)
        locs = dict(cfg.get("install_locations", {}))
        locs["antigravity"] = {"ledger_root": str(self.a), "ghost_root": str(self.ghost)}
        locs["aside"] = {"ledger_root": str(self.a), "ghost_root": str(self.ghost)}
        runtime_config.save_config({"install_locations": locs})

        # Acquire install lock as migrate_ledger requires
        self.lock_ctx = install_lock.command_lock(self.ghost / "install.lock", owner="test:migrate")
        self.enterContext(self.lock_ctx)

        # Fake Aside watcher participant
        self.aside_effects = FakeAsideWatcherEffects(running=True)
        self.aside_reg = {
            "profile": "0",
            "token": "tok0",
            "home": str(self.home),
            "adapters_root": str(self.ghost / "adapters"),
            "runtime_root": str(self.ghost / "runtime" / "current"),
            "script": str(self.home / ".ghost-alice/adapters/bin/aside_sync.py"),
            "lifetime_file": str(self.home / ".ghost-alice/adapters/aside-0.enabled"),
            "login_file": str(self.home / "Library/LaunchAgents/org.ghost-alice.aside.0.plist"),
            "manifest_path": str(self.ghost / "adapters/manifest.json"),
            "config_path": str(self.ghost / "config.json"),
        }
        self.aside_p = aside_participant.AsideWatcherParticipant(
            self.ghost, self.aside_reg, effects=self.aside_effects, platform="darwin"
        )

    def test_installed_ledger_locations_observes_all_four_hosts(self):
        observed = transaction.installed_ledger_locations(ghost_root=self.ghost)
        self.assertIn(self.a, observed.roots)
        self.assertEqual(set(observed.roots[self.a]["hosts"].keys()), {"claude", "antigravity", "aside"})
        self.assertEqual(observed.host_binding_states.get("claude"), "bound")
        self.assertEqual(observed.host_binding_states.get("antigravity"), "bound")
        self.assertEqual(observed.host_binding_states.get("aside"), "bound")
        self.assertEqual(observed.host_binding_states.get("codex"), "absent")

    def test_publish_uses_composite_all_participants(self):
        with mock.patch.object(participants, "all_participants", return_value=[self.aside_p]) as all_p, \
                mock.patch.object(install_transaction, "publish") as pub:
            ctx = mock.Mock(
                platform="claude",
                record_source={"root": str(self.home), "commit": "abc", "dirty": "clean"},
            )
            result = transaction.publish(ctx, [])
        self.assertTrue(result.ok)
        all_p.assert_called_once()
        self.assertEqual(pub.call_args.args[1], [self.aside_p])

    def test_migration_barrier_stages_aside_before_resuming_writes(self):
        with mock.patch.object(
            participants,
            "ledger_migration_participants",
            return_value=([self.aside_p], None),
        ), mock.patch.object(gateway_participant, "participants", return_value=[]):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)

        self.assertEqual(result.status, "complete", result)
        # Step 7 ran start -> ready while barrier was STILL ACTIVE!
        self.assertEqual(len(self.aside_effects.barrier_seen_at_start_ready), 1)
        self.assertIsNotNone(self.aside_effects.barrier_seen_at_start_ready[0])
        # Step 8 cleared barrier and then called enable_writes -> STAGE_WRITE_ENABLED!
        self.assertEqual(
            self.aside_effects.events,
            [("stop", "0"), ("start", "0"), ("ready", "0"), ("enable_writes", "0")],
        )
        self.assertEqual(self.aside_p.stage, aside_participant.STAGE_WRITE_ENABLED)
        self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=True))
        # All 4-host bindings updated to B and A retired & cleaned up!
        cfg = runtime_config.load_config(strict=True)
        for host in ("claude", "antigravity", "aside"):
            self.assertEqual(cfg["install_locations"][host]["ledger_root"], str(self.b))
        self.assertIn(str(self.a), cfg["retired_ledger_roots"])
        self.assertFalse(self.a.exists())
        self.assertEqual(self.ledger.read_session_state(root=self.b, platform="claude", session_id="s1"), self.before)

    def test_pre_commit_abort_clears_migration_barrier_and_restores_aside(self):
        with mock.patch.object(
            participants,
            "ledger_migration_participants",
            return_value=([self.aside_p], None),
        ), mock.patch.object(self.ledger, "snapshot_roots", side_effect=OSError("snapshot aborted")):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)

        self.assertEqual(result.status, "restored", result)
        # Barrier MUST be cleared on pre-commit abort so no stale barrier remains!
        self.assertIsNone(ledger_access.read_migration_barrier(self.ghost, strict=True))
        # Aside watcher restored back to write_enabled
        self.assertEqual(self.aside_p.stage, aside_participant.STAGE_WRITE_ENABLED)
        self.assertTrue(self.a.is_dir())

    def _defer_cleanup(self):
        # Complete move while holding cleanup so A remains on disk with a valid journal
        with mock.patch.object(
            participants,
            "ledger_migration_participants",
            return_value=([self.aside_p], None),
        ), mock.patch.object(install_transaction, "cleanup_completed", return_value=()):
            res = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(res.status, "cleanup_failed")
        self.assertTrue(self.a.is_dir())
        journal = next(
            install_transaction.Journal.load(self.ghost, p.name)
            for p in install_transaction.rollbacks_root(self.ghost).iterdir()
            if install_transaction.Journal.load(self.ghost, p.name).data.get("source_cleanup")
        )
        return journal

    def test_cleanup_requires_live_aside_acknowledgement_for_this_instance_and_b(self):
        journal = self._defer_cleanup()
        lifetime = self.aside_p.lifetime_file
        self.aside_effects.write_lifetime(lifetime, self.aside_p.token)
        ack_file = lifetime.with_suffix(".ready")
        ack = dict(pid=4242, lifetime_id=self.aside_p.token, ledger_root=str(self.b), generation=journal.txid)
        removal = journal.data["source_cleanup"]

        with mock.patch.object(aside_participant, "participants", return_value=[self.aside_p]):
            for changes in (dict(ledger_root=str(self.a)), dict(generation="other"), dict(pid=7777),
                            dict(lifetime_id="someone-else")):
                with self.subTest(changes=changes):
                    ack_file.write_text(json.dumps(dict(ack, **changes)))
                    with self.assertRaisesRegex(ValueError, "Aside"):
                        transaction.cleanup_record_source(self.ghost, removal)
                    self.assertTrue(self.a.is_dir())
            ack_file.write_text(json.dumps(ack))

            def observed(platforms, *, exclude_managed_watchers=False, managed_watchers=()):
                bound = exclude_managed_watchers and [item.pid for item in managed_watchers] == [4242]
                return {host: hosts.WriterObservation("running" if host == "aside" and not bound else "absent")
                        for host in platforms}

            with mock.patch.object(hosts, "observe_writers", side_effect=observed):
                self.assertEqual(transaction.cleanup_record_source(self.ghost, removal), "removed")

    def test_cleanup_checks_registered_project_adapters_for_changed_or_unreadable_references(self):
        from installer import adapter_model, adapter_transaction

        removal = self._defer_cleanup().data["source_cleanup"]
        project = self.home / "project"
        manifest = project / adapter_model.PROJECT_MANIFEST
        manifest.parent.mkdir(parents=True)
        reader = project / adapter_model.PROJECT_ASIDE_SYNC
        reader.write_bytes(b"project reader")
        registration = dict(schema=1, hosts=["aside"], created_dirs=[], block="installed",
                            agents_created=True, hooks_created=False, hook=None,
                            files={adapter_model.PROJECT_COMMON: "0" * 64,
                                   adapter_model.PROJECT_ASIDE_SYNC: adapter_transaction.digest(reader.read_bytes())})
        for raw in ("{broken", json.dumps(dict(registration, ledger_root=str(self.a)))):
            manifest.write_text(raw)
            with self.assertRaisesRegex(ValueError, "project"):
                transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir())
        manifest.write_text(json.dumps(registration))
        reader.write_bytes(b"modified reader")
        with self.assertRaisesRegex(ValueError, "project"):
            transaction.cleanup_record_source(self.ghost, removal)
        reader.write_bytes(b"project reader")
        self.assertEqual(transaction.cleanup_record_source(self.ghost, removal), "removed")

    def test_seven_condition_retired_ledger_cleanup_preserves_a_when_any_condition_fails(self):
        removal = self._defer_cleanup().data["source_cleanup"]

        # Condition 2 failure: corrupt B SQLite DB -> MUST preserve A!
        b_db = self.b / "ghost-state.sqlite3"
        good_db_bytes = b_db.read_bytes()
        b_db.write_bytes(b"corrupted non-sqlite bytes")
        try:
            with self.assertRaises(ValueError):
                transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir())
        finally:
            b_db.write_bytes(good_db_bytes)

        # Condition 3 failure: Aside config still references A -> MUST preserve A!
        cfg = runtime_config.load_config(strict=True)
        good_cfg = json.loads(json.dumps(cfg))
        cfg["install_locations"]["aside"]["ledger_root"] = str(self.a)
        runtime_config.save_config(cfg)
        try:
            with self.assertRaises(ValueError):
                transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir())
        finally:
            runtime_config.save_config(good_cfg)

        # Condition 5 failure: unreadable Aside manifest -> MUST preserve A!
        with mock.patch.object(
            aside_participant,
            "participants",
            return_value=[aside_participant.UnreadableAsideManifestParticipant("corrupt", self.ghost / "adapters")],
        ):
            with self.assertRaises(ValueError):
                transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir())

        # Condition 6 failure: post-snapshot extra file in A -> MUST preserve A!
        extra = self.a / "post-snapshot.txt"
        extra.write_text("new data", encoding="utf-8")
        try:
            with self.assertRaises(ValueError):
                transaction.cleanup_record_source(self.ghost, removal)
            self.assertTrue(self.a.is_dir())
        finally:
            extra.unlink()

        # When all 7 conditions hold -> A is cleanly removed!
        with mock.patch.object(gateway_participant, "participants", return_value=[]):
            status = transaction.cleanup_record_source(self.ghost, removal)
        self.assertEqual(status, "removed")
        self.assertFalse(self.a.exists())

    def test_post_commit_resume_failure_never_rolls_back_b_to_a(self):
        self.aside_effects.confirm_ready = lambda *args, **kwargs: False
        with mock.patch.object(
            participants,
            "ledger_migration_participants",
            return_value=([self.aside_p], None),
        ):
            result = transaction.migrate_ledger(self.a, writers_stopped=True)
        self.assertEqual(result.status, "resume_incomplete", result)
        # Committed B data and retired A config MUST be preserved (no rollback to A!)
        cfg = runtime_config.load_config(strict=True)
        self.assertEqual(cfg["install_locations"]["claude"]["ledger_root"], str(self.b))
        self.assertEqual(cfg["install_locations"]["antigravity"]["ledger_root"], str(self.b))
        self.assertEqual(cfg["install_locations"]["aside"]["ledger_root"], str(self.b))
        self.assertIn(str(self.a), cfg["retired_ledger_roots"])
        self.assertEqual(self.ledger.read_session_state(root=self.b, platform="claude", session_id="s1"), self.before)
        txid, = install_transaction.unfinished(self.ghost)
        self.assertEqual(install_transaction.Journal.load(self.ghost, txid).phase, "committed")

    def test_record_move_writers_checks_composite_participants(self):
        bindings = {self.a: {"hosts": {"claude": {}, "aside": {}}}}
        with mock.patch.object(
            record_move.hosts,
            "observe_writers",
            return_value={"claude": hosts.WriterObservation("absent"), "aside": hosts.WriterObservation("absent")},
        ), mock.patch.object(
            participants,
            "ledger_migration_participants",
            return_value=([], "Aside manifest unreadable"),
        ):
            blocked = record_move._writers(self.a, self.b, bindings)
        self.assertEqual(blocked, [("move_service_blocked", {"cause": "Aside manifest unreadable"})])


class HostShutdownAndAdapterIsolationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))

    def test_confirm_host_shutdown_forwards_desktop_hosts_scope(self):
        captured: list[tuple[tuple[str, ...], bool, tuple[str, ...] | None]] = []

        def fake_observe(platforms, *, include_desktops=False, desktop_hosts=None):
            captured.append((tuple(platforms), include_desktops, None if desktop_hosts is None else tuple(desktop_hosts)))
            return {"claude": hosts.WriterObservation("absent")}

        with mock.patch.object(hosts, "observe_writers", side_effect=fake_observe):
            ok = cli.confirm_host_shutdown(["claude"], interactive=False)
        self.assertTrue(ok)
        self.assertEqual(captured, [(("claude",), True, ("claude",))])

    def test_unexplicit_doctor_and_status_inspect_both_antigravity_and_aside(self):
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        aside_db = self.home / ".aside" / "u" / "0" / "state.db"
        aside_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(aside_db)) as conn:
            conn.executescript(
                """
                CREATE TABLE projects(id TEXT, workspace_path TEXT);
                CREATE TABLE sessions(id TEXT, project_id TEXT, cwd TEXT, trigger TEXT,
                    parent_id TEXT, branched_from TEXT, detached_from_project INT,
                    incognito INT, ephemeral INT, created_at INT);
                CREATE TABLE session_turns(id INT, session_id TEXT, turn_id TEXT,
                    user_message TEXT, final_assistant_message TEXT, finished_at INT,
                    aborted_at INT, resume_attempts INT, steering_messages TEXT);
                """
            )
        from installer import adapter_install
        adapter_install.sync("install", home=self.home, start=False)

        seen_hosts: list[str] = []
        orig_doctor = diagnostics.run_doctor

        def track_doctor(ctx):
            seen_hosts.append(ctx.platform)
            return orig_doctor(ctx)

        with mock.patch.object(diagnostics, "run_doctor", side_effect=track_doctor), \
             mock.patch.object(cli.adapters, "sync", wraps=cli.adapters.sync) as sync_spy:
            rc = cli.main(["--doctor"])
        self.assertEqual(rc, 0)
        sync_spy.assert_called_once_with("doctor", start=False)
        self.assertEqual(seen_hosts, ["antigravity", "aside"])

    def test_single_host_adapter_install_and_uninstall_preserve_other_adapter_host(self):
        self.enterContext(installer_observations())
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        aside_dir = self.home / ".aside" / "u" / "0"
        aside_dir.mkdir(parents=True)
        from installer import adapter_install

        # Install ONLY antigravity -> Aside files must NOT be touched or started.
        res_ag = adapter_install.sync("install", home=self.home, start=False, target_hosts=("antigravity",))
        self.assertEqual(res_ag.hosts, ("antigravity",))
        self.assertTrue((self.home / ".gemini/config/plugins/ghost-alice/hooks.json").is_file())
        self.assertFalse((aside_dir / "AGENTS.md").exists())

        # Now install ONLY aside -> Antigravity files remain intact, Aside added.
        res_aside = adapter_install.sync("install", home=self.home, start=False, target_hosts=("aside",))
        self.assertEqual(res_aside.hosts, ("antigravity", "aside:0"))
        self.assertTrue((self.home / ".gemini/config/plugins/ghost-alice/hooks.json").is_file())
        self.assertTrue((aside_dir / "AGENTS.md").is_file())

        # Uninstall ONLY aside -> Antigravity plugin & hooks MUST remain intact!
        res_rm_aside = adapter_install.sync("uninstall", home=self.home, target_hosts=("aside",))
        self.assertEqual(res_rm_aside.hosts, ("antigravity",))
        self.assertFalse((aside_dir / "AGENTS.md").exists())
        self.assertTrue((self.home / ".gemini/config/plugins/ghost-alice/hooks.json").is_file())
        self.assertTrue((self.home / ".ghost-alice/adapters/manifest.json").is_file())

        # Uninstall ONLY antigravity -> all adapters removed and manifest deleted.
        res_rm_ag = adapter_install.sync("uninstall", home=self.home, target_hosts=("antigravity",))
        self.assertEqual(res_rm_ag.hosts, ())
        self.assertFalse((self.home / ".gemini/config/plugins/ghost-alice/hooks.json").exists())
        self.assertFalse((self.home / ".ghost-alice/adapters/manifest.json").exists())

    def test_windows_observe_writers_inspects_product_name_for_non_native_hosts_when_include_desktops_false(self):
        inspect_flags: list[bool] = []

        def fake_rows(include_desktops):
            inspect_flags.append(bool(include_desktops))
            return [
                {
                    "ProcessId": 4201,
                    "ParentProcessId": 100,
                    "SessionId": 1,
                    "Name": "Aside.exe",
                    "ExecutablePath": r"C:\Users\dev\AppData\Local\Programs\Aside\Aside.exe",
                    "CommandLine": r'"C:\Users\dev\AppData\Local\Programs\Aside\Aside.exe"',
                    "ProductName": "Aside" if include_desktops else None,
                    "CodexRoot": None,
                    "MainWindowHandle": 555,
                    "StartTime": 133000000000000000,
                    "WindowLookupError": None,
                }
            ]

        with mock.patch.object(hosts, "_windows_process_rows", side_effect=fake_rows):
            observed = hosts.observe_writers(["claude", "aside"], platform="win32", include_desktops=False)
        self.assertEqual(inspect_flags, [True])
        self.assertEqual(observed["aside"].state, "running")
        self.assertEqual(observed["aside"].pids, (4201,))


class FourHostSelectionAndLiveDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, installer_env(self.home), clear=True))

    def _create_aside_db(self) -> Path:
        aside_db = self.home / ".aside" / "u" / "0" / "state.db"
        aside_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(aside_db)) as conn:
            conn.executescript(
                """
                CREATE TABLE projects(id TEXT, workspace_path TEXT);
                CREATE TABLE sessions(id TEXT, project_id TEXT, cwd TEXT, trigger TEXT,
                    parent_id TEXT, branched_from TEXT, detached_from_project INT,
                    incognito INT, ephemeral INT, created_at INT);
                CREATE TABLE session_turns(id INT, session_id TEXT, turn_id TEXT,
                    user_message TEXT, final_assistant_message TEXT, finished_at INT,
                    aborted_at INT, resume_attempts INT, steering_messages TEXT);
                """
            )
        return aside_db

    def test_explicit_update_platform_aside_and_antigravity_uses_adapter_manifest(self):
        from installer import source

        # Neither adapter installed -> explicit update fails with adapter-specific message
        for host in ("aside", "antigravity"):
            with self.assertRaisesRegex(ValueError, f"no installed {host} adapter"):
                source.reinstall_selection(None, core=({}, {}), platform=host)

        # Install ONLY aside -> update --platform aside succeeds, antigravity still fails
        self._create_aside_db()
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("aside",))
        self.assertEqual(source.reinstall_selection(None, core=({}, {}), platform="aside"), {"aside": []})
        with self.assertRaisesRegex(ValueError, "no installed antigravity adapter"):
            source.reinstall_selection(None, core=({}, {}), platform="antigravity")

        # Install antigravity too -> both explicit adapter updates succeed even with native hosts present
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("antigravity",))
        native_core = {"claude": ["task-router"], "codex": ["task-router"]}
        self.assertEqual(source.reinstall_selection(None, core=({}, native_core), platform="antigravity"), {"antigravity": []})
        self.assertEqual(source.reinstall_selection(None, core=({}, native_core), platform="aside"), {"aside": []})
        self.assertEqual(source.reinstall_selection(None, core=({}, native_core), platform="claude"), {"claude": ["task-router"]})

    def test_unexplicit_doctor_and_status_run_all_four_hosts_and_aggregate_exit_codes(self):
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity").mkdir(parents=True)
        self._create_aside_db()
        adapter_install.sync("install", home=self.home, start=False)

        for flag, fn_name in (("--doctor", "run_doctor"), ("--status", "check_status")):
            seen: list[str] = []

            def fake_diag(ctx):
                seen.append(ctx.platform)
                return 1 if ctx.platform == "antigravity" else 0

            with self.subTest(flag=flag), \
                 mock.patch.object(diagnostics, fn_name, side_effect=fake_diag), \
                 mock.patch.object(cli.adapters, "sync") as sync_spy:
                rc = cli.main([flag])
            self.assertEqual(seen, ["claude", "codex", "antigravity", "aside"])
            self.assertEqual(rc, 1)
            sync_spy.assert_called_once_with(flag.lstrip("-"), start=False)

    def test_inspect_aside_host_requires_live_process_and_reports_unknown_on_observe_failure(self):
        self._create_aside_db()
        adapter_install.sync("install", home=self.home, start=False, target_hosts=("aside",))

        # Token file exists on disk, but NO live watcher process -> MUST be not_running, NOT verified!
        stopped_effects = FakeAsideWatcherEffects(running=False)
        stopped_summary = diagnostics.inspect_aside_host(self.home, watcher_effects=stopped_effects)
        self.assertEqual(stopped_summary["installed"], "verified")
        self.assertEqual(stopped_summary["configured"], "verified")
        self.assertEqual(stopped_summary["runtime_started"], "not_running")

        # Live watcher process observed AND matching token -> verified!
        running_effects = FakeAsideWatcherEffects(running=True)
        running_summary = diagnostics.inspect_aside_host(self.home, watcher_effects=running_effects)
        self.assertEqual(running_summary["runtime_started"], "verified")

        # Observation failure (AsideServiceError) -> MUST be unknown (fail closed)!
        broken_effects = FakeAsideWatcherEffects(running=False)
        broken_effects.observe_running = mock.Mock(
            side_effect=aside_participant.AsideServiceError("ps failed", phase="observe")
        )
        unknown_summary = diagnostics.inspect_aside_host(self.home, watcher_effects=broken_effects)
        self.assertEqual(unknown_summary["runtime_started"], "unknown")
        self.assertIn("ps failed", unknown_summary["detail"])

    def test_global_rule_blocks_cli_enforces_require_common(self):
        src = self.home / "no_placeholder.md"
        src.write_text("# Ghost-ALICE Claude Bootstrap\nNo common placeholder here.\n", encoding="utf-8")
        dest = self.home / "CLAUDE.md"
        rc = global_rule_blocks.main(["claude-merge", "--source", str(src), "--dest", str(dest)])
        self.assertEqual(rc, 1)
        self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()

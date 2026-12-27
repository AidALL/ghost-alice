#!/usr/bin/env python3
"""Test versioned hook payloads, direct Python commands and profile selection."""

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

SHARED = Path(__file__).resolve().parent
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import hook_definitions
import hook_profile_gate
import install_destination

GATE_SCRIPT = SHARED / "hook_profile_gate.py"
DEFINITIONS_FILE = SHARED / "hook_definitions.py"


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _sample_binding(root: Path, platform: str = "codex") -> str:
    destination = install_destination.InstallDestination(
        mode="normal",
        owned_root=str(root),
        platform_dir=str(root / (".claude" if platform == "claude" else ".codex")),
        skills_dir=str(root / "skills"),
        ghost_root=str(root / ".ghost-alice"),
        ledger_root=str(root / "ledger"),
        project_root=str(root),
        core_source_root=str(SHARED.parent),
    )
    return install_destination.encode_binding(destination.binding())


class ZeroRegexAndLayerTests(unittest.TestCase):
    def test_no_regex_imports_in_hook_definitions_and_hook_profile_gate(self):
        for path in (DEFINITIONS_FILE, GATE_SCRIPT):
            with self.subTest(file=path.name):
                self.assertNotIn("re", _imported_names(path))

    def test_hook_definitions_imports_only_stdlib(self):
        imported = _imported_names(DEFINITIONS_FILE)
        self.assertEqual(imported - set(sys.stdlib_module_names) - {"__future__"}, set())

    def test_host_and_flag_constants(self):
        self.assertEqual(hook_definitions.SUPPORTED_PLATFORMS, ("claude", "codex"))
        self.assertEqual(hook_definitions.NATIVE_HOOK_PLATFORMS, ("claude", "codex"))
        self.assertEqual(hook_definitions.ALL_HOSTS, ("claude", "codex", "antigravity", "aside"))
        self.assertEqual(hook_definitions.ISOLATED_PYTHON_FLAGS, ("-I", "-B", "-X", "utf8"))
        self.assertEqual(hook_definitions.HOOK_INVOCATION_SCHEMA_V2, "ghost-alice-hook-invocation.v2")

    def test_is_safe_id_and_safe_id_re_compatibility_shim(self):
        for valid in ("a", "session-intent", "addon-123", "x0-y9"):
            with self.subTest(valid=valid):
                self.assertTrue(hook_definitions.is_safe_id(valid))
                self.assertIsNotNone(hook_definitions.SAFE_ID_RE.fullmatch(valid))
        for invalid in ("", "A", "1abc", "-abc", "a_b", "a b", "abc\n", "abc!", None, 123):
            with self.subTest(invalid=invalid):
                self.assertFalse(hook_definitions.is_safe_id(invalid))
                if isinstance(invalid, str):
                    self.assertIsNone(hook_definitions.SAFE_ID_RE.fullmatch(invalid))
        self.assertEqual(hook_definitions.SAFE_ID_RE.pattern, "^[a-z][a-z0-9-]*$")

    def test_is_python_executable_name(self):
        for valid in (
            "python",
            "python3",
            "python3.11",
            "python3.14",
            "python.exe",
            "python3.exe",
            "python3.14.exe",
            "python.EXE",
            "python3.11.Exe",
        ):
            with self.subTest(valid=valid):
                self.assertTrue(hook_definitions.is_python_executable_name(valid))
        for invalid in (
            "",
            ".exe",
            "python2",
            "python3.",
            "python3.evil",
            "python3.11.1",
            "python3.\u0661",
            "pythonw.exe",
            "bash",
            "node",
            "mypython3",
            None,
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(hook_definitions.is_python_executable_name(invalid))

    def test_is_env_assignment(self):
        for valid in ("FOO=1", "_BAR=", "A_1=hello=world", "X=line1\nline2"):
            with self.subTest(valid=valid):
                self.assertTrue(hook_definitions.is_env_assignment(valid))
        for invalid in ("", "=1", "1FOO=1", "FOO", "-u", "FOO-BAR=1", None):
            with self.subTest(invalid=invalid):
                self.assertFalse(hook_definitions.is_env_assignment(invalid))


class StructuredPayloadV2Tests(unittest.TestCase):
    def test_encode_and_parse_structured_v2_payload_round_trip(self):
        for runtime in ("python", "node"):
            for non_blocking in (False, True):
                with self.subTest(runtime=runtime, non_blocking=non_blocking):
                    encoded = hook_definitions.encode_structured_hook_payload(
                        runtime=runtime,
                        script_path="/opt/ghost-alice/_shared/hook.py",
                        arguments=("--platform", "codex", "한글 $HOME ; echo"),
                        script_id="session-start",
                        non_blocking=non_blocking,
                    )
                    parsed = hook_definitions.parse_structured_hook_payload(encoded)
                    self.assertEqual(
                        parsed,
                        {
                            "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                            "runtime": runtime,
                            "script_id": "session-start",
                            "script_path": "/opt/ghost-alice/_shared/hook.py",
                            "arguments": ["--platform", "codex", "한글 $HOME ; echo"],
                            "non_blocking": non_blocking,
                        },
                    )
                    # Canonical deterministic encoding
                    encoded_again = hook_definitions.encode_structured_hook_payload(
                        runtime=runtime,
                        script_path="/opt/ghost-alice/_shared/hook.py",
                        arguments=["--platform", "codex", "한글 $HOME ; echo"],
                        script_id="session-start",
                        non_blocking=non_blocking,
                    )
                    self.assertEqual(encoded, encoded_again)

    def test_encode_rejects_invalid_inputs(self):
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(runtime="bash", script_path="/tmp/a.sh")
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(runtime="python", script_path="")
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(runtime="python", script_path="/tmp/a.py\n")
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(
                runtime="python", script_path="/tmp/a.py", arguments="--bad-bare-string"
            )
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(
                runtime="python", script_path="/tmp/a.py", arguments=[123]  # type: ignore[list-item]
            )
        with self.assertRaises(ValueError):
            hook_definitions.encode_structured_hook_payload(
                runtime="python", script_path="/tmp/a.py", non_blocking=1  # type: ignore[arg-type]
            )

    def test_parse_structured_payload_returns_none_for_legacy_or_malformed(self):
        legacy_or_bad = [
            "__GHOST_ALICE_HOOK_PYTHON__ /abs/script.py --platform codex || true",
            "not json at all",
            "[]",
            "{}",
            json.dumps({
                "schema_version": "ghost-alice-hook-invocation.v1",
                "runtime": "python",
                "script_id": "",
                "script_path": "/abs/a.py",
                "arguments": [],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "sh",
                "script_id": "",
                "script_path": "/abs/a.py",
                "arguments": [],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "",
                "arguments": [],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "/abs/a.py",
                "arguments": ["ok", 1],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "/abs/a.py",
                "arguments": [],
                "non_blocking": 1,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "/abs/a.py",
                "arguments": [],
                "non_blocking": False,
                "extra": "unexpected",
            }),
            # Duplicate JSON key
            (
                '{"schema_version":"ghost-alice-hook-invocation.v2","runtime":"python",'
                '"runtime":"node","script_id":"","script_path":"/abs/a.py",'
                '"arguments":[],"non_blocking":false}'
            ),
        ]
        for raw in legacy_or_bad:
            with self.subTest(raw=raw[:60]):
                self.assertIsNone(hook_definitions.parse_structured_hook_payload(raw))


class ThreeFormatExternalParserTests(unittest.TestCase):
    def setUp(self):
        self.v1_payload = "__GHOST_ALICE_HOOK_PYTHON__ '/opt/ga/hook.py' --platform codex"
        self.v2_payload = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_path="/opt/ga/hook.py",
            arguments=("--platform", "codex"),
            script_id="session-intent",
            non_blocking=False,
        )
        self.script = "/Users/tester/.ghost-alice/runtime/current/_shared/hook_profile_gate.py"
        self.binding = _b64(json.dumps({"destination": {"mode": "normal"}}))

    def _legacy_shell_argv(self, payload: str) -> list[str]:
        launcher = hook_definitions.POSIX_HOOK_PYTHON_LAUNCHER.replace(
            "__GHOST_ALICE_INSTALL_PYTHON__",
            shlex.quote("/opt/homebrew/bin/python3.14"),
        )
        args = hook_definitions.encode_hook_runner_args("session-intent", payload, "codex", self.binding)
        return ["/bin/sh", "-c", launcher, "ghost-alice-python", self.script, *args]

    def test_parses_all_three_formats_via_argv_and_command(self):
        args_v1 = hook_definitions.encode_hook_runner_args("session-intent", self.v1_payload, "codex", self.binding)
        args_v2 = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "codex", self.binding)

        cases = [
            (
                "legacy_shell_v1_with_v1_payload",
                self._legacy_shell_argv(self.v1_payload),
                "legacy_shell_v1",
                "/opt/homebrew/bin/python3.14",
                "v1",
                self.v1_payload,
            ),
            (
                "legacy_shell_v1_with_v2_payload",
                self._legacy_shell_argv(self.v2_payload),
                "legacy_shell_v1",
                "/opt/homebrew/bin/python3.14",
                "v2",
                self.v2_payload,
            ),
            (
                "direct_python_isolated_v2",
                ["/opt/homebrew/bin/python3.14", "-I", "-B", "-X", "utf8", self.script, *args_v2],
                "direct_python_isolated_v2",
                "/opt/homebrew/bin/python3.14",
                "v2",
                self.v2_payload,
            ),
            (
                "legacy_direct_python_v1_no_flags",
                ["/usr/bin/python3", self.script, *args_v1],
                "legacy_direct_python_v1",
                "/usr/bin/python3",
                "v1",
                self.v1_payload,
            ),
            (
                "legacy_direct_python_v1_dash_B",
                ["/usr/bin/python3.11", "-B", self.script, *args_v1],
                "legacy_direct_python_v1",
                "/usr/bin/python3.11",
                "v1",
                self.v1_payload,
            ),
        ]
        for label, argv, expected_format, expected_interp, expected_ver, expected_payload in cases:
            with self.subTest(label=label):
                from_argv = hook_definitions.parse_hook_runner_argv(argv)
                self.assertIsNotNone(from_argv)
                assert from_argv is not None
                self.assertEqual(from_argv["format"], expected_format)
                self.assertEqual(from_argv["interpreter"], expected_interp)
                self.assertEqual(from_argv["payload_version"], expected_ver)
                self.assertEqual(from_argv["script"], str(Path(self.script)))
                self.assertEqual(from_argv["hook_id"], "session-intent")
                self.assertEqual(from_argv["platform"], "codex")
                self.assertEqual(from_argv["command"], expected_payload)
                self.assertEqual(from_argv["binding"], self.binding)

                command_str = shlex.join(argv) + " # [hook-runner:session-intent]"
                from_cmd = hook_definitions.parse_hook_runner_command(command_str)
                self.assertEqual(from_cmd, from_argv)

    def test_strict_isolated_flag_order_rejects_wrong_order_or_extra_flags(self):
        args = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "codex", self.binding)
        bad_flag_lists = [
            ["-B", "-I", "-X", "utf8"],
            ["-I", "-X", "utf8", "-B"],
            ["-X", "utf8", "-I", "-B"],
            ["-I", "-B", "-X", "utf8", "-u"],
            ["-I", "-B", "-X", "utf8", "-E"],
            ["-I", "-B"],
            ["-I", "-X", "utf8"],
            ["-I"],
            ["-I", "-B", "-Xutf8"],
            ["-IB", "-X", "utf8"],
            ["-I", "-B", "-X", "dev"],
            ["-u"],
            ["-B", "-u"],
        ]
        for flags in bad_flag_lists:
            with self.subTest(flags=flags):
                argv = ["/opt/homebrew/bin/python3.14", *flags, self.script, *args]
                self.assertIsNone(hook_definitions.parse_hook_runner_argv(argv))
                self.assertIsNone(hook_definitions.parse_hook_runner_command(shlex.join(argv)))

    def test_inspect_environment_strips_env_and_assignments(self):
        args = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "claude", self.binding)
        argv = [
            "/usr/bin/env",
            "FOO=bar",
            "MULTILINE=a\nb",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-X",
            "utf8",
            self.script,
            *args,
        ]
        self.assertIsNone(hook_definitions.parse_hook_runner_argv(argv, inspect_environment=False))
        parsed = hook_definitions.parse_hook_runner_argv(argv, inspect_environment=True)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], "direct_python_isolated_v2")
        self.assertEqual(parsed["interpreter"], "/usr/bin/python3")
        self.assertEqual(parsed["platform"], "claude")

    def test_parse_hook_runner_argv_accepts_windows_trailing_hash_comment_args(self):
        args = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "codex", self.binding)
        win_argv = [
            r"C:\Python311\python.exe",
            "-I",
            "-B",
            "-X",
            "utf8",
            r"C:\Users\tester\.ghost-alice\runtime\current\_shared\hook_profile_gate.py",
            *args,
            "#",
            "[hook-runner:session-intent]",
        ]
        parsed = hook_definitions.parse_hook_runner_argv(win_argv)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], "direct_python_isolated_v2")
        self.assertEqual(parsed["interpreter"], r"C:\Python311\python.exe")
        self.assertEqual(parsed["payload_version"], "v2")

        # Extra non-comment arg must still be rejected
        self.assertIsNone(hook_definitions.parse_hook_runner_argv([*win_argv[:-2], "--extra"]))

    def test_rejects_relative_interpreter_and_relative_script(self):
        args = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "codex", self.binding)
        self.assertIsNone(
            hook_definitions.parse_hook_runner_argv(["./python3", "-I", "-B", "-X", "utf8", self.script, *args])
        )
        self.assertIsNone(
            hook_definitions.parse_hook_runner_argv(
                ["/usr/bin/python3", "-I", "-B", "-X", "utf8", "relative/hook_profile_gate.py", *args]
            )
        )

    def test_rewrite_hook_runner_command_preserves_all_three_formats(self):
        new_binding = _b64(json.dumps({"destination": {"mode": "normal", "ledger_root": "/new/ledger"}}))
        new_v2_payload = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_path="/opt/ga/hook.py",
            arguments=("--platform", "codex", "--root", "/new/ledger"),
            script_id="session-intent",
            non_blocking=False,
        )
        args_v1 = hook_definitions.encode_hook_runner_args("session-intent", self.v1_payload, "codex", self.binding)
        args_v2 = hook_definitions.encode_hook_runner_args("session-intent", self.v2_payload, "codex", self.binding)

        win_spec = hook_definitions.ExecutionSpec(
            interpreter=r"C:\Python311\python.exe",
            script=r"C:\Users\tester\hook_profile_gate.py",
            arguments=tuple(args_v2),
        )
        posix_spec = hook_definitions.ExecutionSpec(
            interpreter="/opt/homebrew/bin/python3.14",
            script=self.script,
            arguments=tuple(args_v2),
        )

        commands = [
            ("legacy_shell_v1", shlex.join(self._legacy_shell_argv(self.v1_payload)) + " # [hook-runner:session-intent]"),
            ("legacy_direct_python_v1", shlex.join(["/usr/bin/python3", "-B", self.script, *args_v1]) + " # [hook-runner:session-intent]"),
            ("direct_python_isolated_v2_posix", hook_definitions.serialize_host_command(posix_spec, os_name="posix", comment="[hook-runner:session-intent]")),
            ("direct_python_isolated_v2_win", hook_definitions.serialize_host_command(win_spec, os_name="nt", comment="[hook-runner:session-intent]")),
        ]
        for label, original in commands:
            with self.subTest(label=label):
                before = hook_definitions.parse_hook_runner_command(original)
                self.assertIsNotNone(before)
                assert before is not None
                rewritten = hook_definitions.rewrite_hook_runner_command(
                    original, binding=new_binding, payload=new_v2_payload
                )
                after = hook_definitions.parse_hook_runner_command(rewritten)
                self.assertIsNotNone(after)
                assert after is not None
                self.assertEqual(after["format"], before["format"])
                self.assertEqual(after["interpreter"], before["interpreter"])
                self.assertEqual(after["binding"], new_binding)
                self.assertEqual(after["command"], new_v2_payload)
                self.assertEqual(after["payload_version"], "v2")
                self.assertIn("# [hook-runner:session-intent]", rewritten)


class DirectPythonSerializationTests(unittest.TestCase):
    def test_posix_serialize_preserves_literal_special_paths(self):
        special_interpreter = "/Users/한글 유저/my dir/it's/$HOME/python3.14"
        special_script = "/Users/한글 유저/dir#1/it's/`id`/hook_profile_gate.py"
        payload = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_path="/Users/한글 유저/hook.py",
            arguments=("--platform", "claude"),
            script_id="session-intent",
        )
        binding = _b64('{"destination":{}}')
        args = tuple(hook_definitions.encode_hook_runner_args("session-intent", payload, "claude", binding))
        spec = hook_definitions.ExecutionSpec(
            interpreter=special_interpreter,
            script=special_script,
            arguments=args,
        )
        rendered = hook_definitions.serialize_host_command(
            spec, os_name="posix", comment="[hook-runner:session-intent]"
        )
        self.assertNotIn("/bin/sh -c", rendered)
        self.assertTrue(rendered.endswith(" # [hook-runner:session-intent]"))

        split_tokens = shlex.split(rendered, comments=True, posix=True)
        self.assertEqual(split_tokens[0], special_interpreter)
        self.assertEqual(tuple(split_tokens[1:5]), hook_definitions.ISOLATED_PYTHON_FLAGS)
        self.assertEqual(split_tokens[5], special_script)
        self.assertEqual(tuple(split_tokens[6:]), args)

        parsed = hook_definitions.parse_hook_runner_command(rendered)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], "direct_python_isolated_v2")
        self.assertEqual(parsed["interpreter"], special_interpreter)
        self.assertEqual(parsed["script"], str(Path(special_script)))
        self.assertEqual(parsed["payload_version"], "v2")

    def test_windows_serialize_preserves_safe_special_paths_and_round_trips(self):
        win_interpreter = r"C:\Users\한글 유저\O'Brien\$HOME\python.exe"
        win_script = r"C:\Users\한글 유저\dir#1\O'Brien\hook_profile_gate.py"
        payload = hook_definitions.encode_structured_hook_payload(
            runtime="python",
            script_path=r"C:\Users\한글 유저\hook.py",
            arguments=("--platform", "codex"),
            script_id="session-intent",
        )
        binding = _b64('{"destination":{}}')
        args = tuple(hook_definitions.encode_hook_runner_args("session-intent", payload, "codex", binding))
        spec = hook_definitions.ExecutionSpec(
            interpreter=win_interpreter,
            script=win_script,
            arguments=args,
        )
        rendered = hook_definitions.serialize_host_command(
            spec, os_name="nt", comment="[hook-runner:session-intent]"
        )
        self.assertNotIn("/bin/sh", rendered)
        self.assertIn(f'"{win_interpreter}"', rendered)
        self.assertIn(f'"{win_script}"', rendered)
        self.assertIn("-I -B -X utf8", rendered)
        self.assertTrue(rendered.endswith(" # [hook-runner:session-intent]"))

        parsed = hook_definitions.parse_hook_runner_command(rendered)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], "direct_python_isolated_v2")
        self.assertEqual(parsed["interpreter"], win_interpreter)
        self.assertEqual(parsed["script"], win_script)
        self.assertEqual(parsed["hook_id"], "session-intent")
        self.assertEqual(parsed["platform"], "codex")
        self.assertEqual(parsed["payload_version"], "v2")

    def test_windows_serialize_rejects_cmd_unsafe_metacharacters(self):
        base = dict(
            interpreter=r"C:\Python311\python.exe",
            script=r"C:\Users\tester\hook_profile_gate.py",
        )
        unsafe_values = [
            'bad"quote',
            "bad%TEMP%var",
            "bad!DELAYED!var",
            "bad\rcarriage",
            "bad\nnewline",
            "bad\x00nul",
        ]
        for bad in unsafe_values:
            with self.subTest(location="interpreter", bad=bad):
                spec = hook_definitions.ExecutionSpec(interpreter=rf"C:\{bad}\python.exe", script=base["script"])
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(spec, os_name="nt")
            with self.subTest(location="script", bad=bad):
                spec = hook_definitions.ExecutionSpec(interpreter=base["interpreter"], script=rf"C:\{bad}\hook.py")
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(spec, os_name="nt")
            with self.subTest(location="argument", bad=bad):
                spec = hook_definitions.ExecutionSpec(**base, arguments=(bad,))
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(spec, os_name="nt")

    def test_serialize_rejects_relative_paths_and_control_chars(self):
        for os_name in ("posix", "nt"):
            with self.subTest(os_name=os_name):
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(
                        hook_definitions.ExecutionSpec(interpreter="python3", script="/abs/hook.py"),
                        os_name=os_name,
                    )
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(
                        hook_definitions.ExecutionSpec(interpreter="/usr/bin/python3", script="relative/hook.py"),
                        os_name=os_name,
                    )
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(
                        hook_definitions.ExecutionSpec(
                            interpreter="/usr/bin/python3", script="/abs/hook.py", arguments=("a\x00b",)
                        ),
                        os_name=os_name,
                    )
                with self.assertRaises(ValueError):
                    hook_definitions.serialize_host_command(
                        hook_definitions.ExecutionSpec(
                            interpreter="/usr/bin/python3", script="/abs/hook.py", arguments=("a\nb",)
                        ),
                        os_name=os_name,
                    )


class HookProfileGateV2ExecutionTests(unittest.TestCase):
    def test_isolated_mode_execution_from_empty_cwd_with_stripped_pythonpath(self):
        with tempfile.TemporaryDirectory() as home_dir, tempfile.TemporaryDirectory() as empty_cwd:
            home = Path(home_dir)
            child_script = home / "child_hook.py"
            child_script.write_text(
                "import json, os, sys\n"
                "payload = json.load(sys.stdin)\n"
                "out = {\n"
                "  'continue': True,\n"
                "  'systemMessage': json.dumps({\n"
                "    'isolated': sys.flags.isolated,\n"
                "    'dont_write_bytecode': sys.flags.dont_write_bytecode,\n"
                "    'utf8_mode': sys.flags.utf8_mode,\n"
                "    'argv': sys.argv[1:],\n"
                "    'prompt': payload.get('prompt', ''),\n"
                "    'ghost_alice_python': os.environ.get('GHOST_ALICE_PYTHON', ''),\n"
                "  }, ensure_ascii=False),\n"
                "}\n"
                "print(json.dumps(out, ensure_ascii=False))\n",
                encoding="utf-8",
            )
            tricky_args = ["--label", "한글 $HOME ; echo evil 'quoted'"]
            v2_json = hook_definitions.encode_structured_hook_payload(
                runtime="python",
                script_path=str(child_script),
                arguments=tricky_args,
                script_id="session-intent",
                non_blocking=False,
            )
            env = {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "PATH": os.environ.get("PATH", ""),
                "GHOST_ALICE_AGENT_VISIBILITY": "strict",
                "GHOST_ALICE_PYTHON": "/stale/ambient/wrong-python",
            }
            stdin_payload = json.dumps(
                {"session_id": "s-isolated-v2", "hook_event_name": "UserPromptSubmit", "prompt": "한글 입력 테스트"},
                ensure_ascii=False,
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    str(GATE_SCRIPT),
                    "run",
                    "session-intent",
                    "codex",
                    _b64(v2_json),
                ],
                input=stdin_payload.encode("utf-8"),
                capture_output=True,
                cwd=empty_cwd,
                env=env,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr.decode("utf-8", errors="replace"))
            emitted = json.loads(result.stdout.decode("utf-8"))
            observed = json.loads(emitted["systemMessage"])
            self.assertEqual(observed["isolated"], 1)
            self.assertEqual(observed["dont_write_bytecode"], 1)
            self.assertEqual(observed["utf8_mode"], 1)
            self.assertEqual(observed["argv"], tricky_args)
            self.assertEqual(observed["prompt"], "한글 입력 테스트")
            self.assertEqual(
                Path(observed["ghost_alice_python"]).resolve(),
                Path(sys.executable).resolve(),
            )

    def test_structured_v2_non_blocking_parity_with_legacy_or_true(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            failing_script = home / "failing_hook.py"
            failing_script.write_text(
                "import sys\n"
                "print('{\"continue\": true, \"systemMessage\": \"check failed\"}')\n"
                "sys.exit(7)\n",
                encoding="utf-8",
            )
            for non_blocking, expected_rc in ((True, 0), (False, 7)):
                with self.subTest(non_blocking=non_blocking):
                    session_id = f"s-nonblocking-{non_blocking}"
                    v2_json = hook_definitions.encode_structured_hook_payload(
                        runtime="python",
                        script_path=str(failing_script),
                        arguments=(),
                        script_id="session-start",
                        non_blocking=non_blocking,
                    )
                    env = {
                        "HOME": str(home),
                        "USERPROFILE": str(home),
                        "GHOST_ALICE_PLATFORM": "codex",
                        "GHOST_ALICE_AGENT_VISIBILITY": "strict",
                    }
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(
                            hook_profile_gate,
                            "_read_stdin",
                            return_value=json.dumps({"session_id": session_id, "hook_event_name": "SessionStart"}),
                        ),
                        contextlib.redirect_stdout(stdout),
                        contextlib.redirect_stderr(stderr),
                    ):
                        rc = hook_profile_gate.run("session-start", _b64(v2_json), platform="codex")
                    self.assertEqual(rc, expected_rc)
                    log_path = (
                        home / ".ghost-alice" / "session-logs" / "codex" / session_id / "strict-hook-output.jsonl"
                    )
                    row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
                    self.assertEqual(row["exit_code"], 7)

    def test_structured_v2_node_runtime_execution_and_rejection_audit(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            fake_node = home / "runtime" / ("node.exe" if os.name == "nt" else "node")
            fake_node.parent.mkdir(parents=True)
            fake_node.write_text("#!/bin/sh\n", encoding="utf-8")
            if os.name != "nt":
                fake_node.chmod(0o755)
            dispatcher = SHARED / "ghost-alice-hook.mjs"
            v2_json = hook_definitions.encode_structured_hook_payload(
                runtime="node",
                script_path=str(dispatcher),
                arguments=("--platform", "codex", "--event", "PreToolUse"),
                script_id="tool-checkpoint",
                non_blocking=True,
            )
            env = {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "GHOST_ALICE_NODE": str(fake_node),
                "GHOST_ALICE_PLATFORM": "codex",
                "GHOST_ALICE_AGENT_VISIBILITY": "strict",
                "PATH": "",
            }
            captured_argv: list[list[str]] = []

            def fake_subprocess_run(argv, **kwargs):
                captured_argv.append(list(argv))
                return subprocess.CompletedProcess(argv, 5, b"{}\n", b"")

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(
                    hook_profile_gate,
                    "_read_stdin",
                    return_value=json.dumps({"session_id": "s-v2-node", "hook_event_name": "PreToolUse"}),
                ),
                mock.patch.object(hook_profile_gate.subprocess, "run", side_effect=fake_subprocess_run),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = hook_profile_gate.run("tool-checkpoint", _b64(v2_json), platform="codex")
            self.assertEqual(rc, 0)  # non_blocking=True
            self.assertEqual(len(captured_argv), 1)
            self.assertEqual(Path(captured_argv[0][0]).resolve(), fake_node.resolve())
            self.assertEqual(captured_argv[0][1:], [str(dispatcher), "--platform", "codex", "--event", "PreToolUse"])

            # Rejection audit extracts inner platform from structured v2 payload without outer platform
            audit_platform = hook_profile_gate._rejection_audit_platform(_b64(v2_json), {})
            self.assertEqual(audit_platform, "codex")

    def test_structured_v2_real_node_dispatcher_when_node_available(self):
        resolved_node = shutil.which("node") or shutil.which("node.exe")
        if not resolved_node:
            self.skipTest("Node runtime is not available")
        with tempfile.TemporaryDirectory() as home_dir, tempfile.TemporaryDirectory() as empty_cwd:
            home = Path(home_dir)
            dispatcher = SHARED / "ghost-alice-hook.mjs"
            v2_json = hook_definitions.encode_structured_hook_payload(
                runtime="node",
                script_path=str(dispatcher),
                arguments=("--platform", "codex", "--event", "PreToolUse"),
                script_id="tool-checkpoint",
                non_blocking=False,
            )
            env = {
                **{key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "WINDIR"}},
                "HOME": str(home),
                "USERPROFILE": str(home),
                "GHOST_ALICE_NODE": str(Path(resolved_node).resolve()),
                "TEMP": str(home),
                "TMP": str(home),
                "GHOST_ALICE_AGENT_VISIBILITY": "minimal",
                "PATH": "",
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    str(GATE_SCRIPT),
                    "run",
                    "tool-checkpoint",
                    "codex",
                    _b64(v2_json),
                ],
                input=json.dumps({"session_id": "s-real-node-v2", "hook_event_name": "PreToolUse"}).encode("utf-8"),
                capture_output=True,
                cwd=empty_cwd,
                env=env,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(json.loads(result.stdout.decode("utf-8")), {})

    def test_structured_v2_rejects_binding_ledger_root_conflict(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            destination = install_destination.InstallDestination(
                mode="normal",
                owned_root=str(home),
                platform_dir=str(home / ".codex"),
                skills_dir=str(home / "skills"),
                ghost_root=str(home / ".ghost-alice"),
                ledger_root=str(home / "ledger"),
                project_root=str(home),
                core_source_root=str(SHARED.parent),
            )
            v2_json = hook_definitions.encode_structured_hook_payload(
                runtime="python",
                script_path=str(SHARED / "session_intent_analyzer_hook.py"),
                arguments=("--root", str(home / "other-ledger")),
                script_id="session-intent",
                non_blocking=False,
            )
            with (
                mock.patch.object(hook_profile_gate, "_read_stdin", return_value="{}"),
                self.assertRaisesRegex(hook_profile_gate.HookCommandRejected, "inner ledger root conflicts"),
            ):
                hook_profile_gate.run(
                    "session-intent",
                    _b64(v2_json),
                    platform="codex",
                    binding=destination.binding(),
                )

    def test_structured_v2_rejects_relative_or_flag_script_path_and_malformed_schema(self):
        for bad_script in ("-c", "relative/hook.py", "./hook.py"):
            with self.assertRaises(ValueError):
                hook_definitions.encode_structured_hook_payload(runtime="python", script_path=bad_script)
            raw_bad = json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": bad_script,
                "arguments": [],
                "non_blocking": False,
            })
            self.assertIsNone(hook_definitions.parse_structured_hook_payload(raw_bad))

        bad_payloads = [
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "-c",
                "arguments": ["print(1)"],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "python",
                "script_id": "",
                "script_path": "relative/hook.py",
                "arguments": [],
                "non_blocking": False,
            }),
            json.dumps({
                "schema_version": hook_definitions.HOOK_INVOCATION_SCHEMA_V2,
                "runtime": "bash",
                "script_id": "",
                "script_path": "/bin/sh",
                "arguments": [],
                "non_blocking": False,
            }),
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(hook_profile_gate.HookCommandRejected):
                    hook_profile_gate.run("tool-checkpoint", _b64(raw), platform="codex")

    def test_parse_hook_runner_command_handles_bare_windows_python_and_hash_in_path(self):
        v2_payload = hook_definitions.encode_structured_hook_payload(
            runtime="python", script_path=r"C:\ga\hook.py", arguments=("--platform", "codex")
        )
        binding = _b64(json.dumps({"destination": {"mode": "normal", "ledger_root": r"C:\ga\ledger"}}))
        args = hook_definitions.encode_hook_runner_args("session-intent", v2_payload, "codex", binding)
        cmd = " ".join([
            "python.exe",
            "-I",
            "-B",
            "-X",
            "utf8",
            r"C:\Users\tester\.ghost-alice\runtime\current\_shared\hook_profile_gate.py",
            *args,
        ])
        parsed = hook_definitions.parse_hook_runner_command(cmd, inspect_environment=False)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["format"], "direct_python_isolated_v2")
        self.assertEqual(parsed["payload_version"], "v2")

        # Unquoted # inside a path token must not truncate || true detection
        self.assertTrue(hook_profile_gate._has_allowed_success_suffix("python3 /tmp/dir#1/hook.py || true"))
        self.assertEqual(
            hook_profile_gate._strip_allowed_suffix("python3 /tmp/dir#1/hook.py || true # [marker]"),
            "python3 /tmp/dir#1/hook.py",
        )

    def test_structural_suffix_and_token_helpers_without_regex(self):
        self.assertEqual(
            hook_profile_gate._split_tokens("  a, b; c\td\ne  "),
            ["a", "b", "c", "d", "e"],
        )
        self.assertEqual(hook_profile_gate._split_tokens(""), [])
        self.assertEqual(hook_profile_gate._split_tokens(None), [])

        self.assertTrue(hook_profile_gate._has_allowed_success_suffix("python3 hook.py || true"))
        self.assertTrue(hook_profile_gate._has_allowed_success_suffix("python3 hook.py || true # [marker]"))
        self.assertTrue(hook_profile_gate._has_allowed_success_suffix("python3 hook.py||true"))
        self.assertEqual(
            hook_profile_gate._strip_allowed_suffix("python3 hook.py || true # [marker]"),
            "python3 hook.py",
        )

        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py"))
        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py || untrue"))
        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py ||| true"))
        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py || true; evil"))
        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py # comment || true"))
        self.assertFalse(hook_profile_gate._has_allowed_success_suffix("python3 hook.py || true\nevil"))


if __name__ == "__main__":
    unittest.main()
